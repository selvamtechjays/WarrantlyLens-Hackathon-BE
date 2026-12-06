"""Eval runner: drives the production voice pipeline (gateway -> tools -> rules -> DB) case by case.

Modes
  oracle  No model. Feeds the expected fields straight into the tools. Validates the dataset against the
          business rules and the harness itself (should always be 100%).
  text    Gemini Live session, mechanic turns sent as text. Measures language understanding, tool use and
          dialogue policy without speech recognition.
  audio   Gemini Live session, mechanic turns streamed as 16 kHz PCM in real time, optionally mixed with
          workshop noise at a target SNR. Measures the full voice path, including noise robustness.

The scripted mechanic: sends the case's turns in order; whenever a read-back is awaiting confirmation it
answers with the case's confirmation phrase; if the agent still needs information after all turns, it
sends the fallback sentence once.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any

from google.genai import types
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.agent.claim_draft import DraftStatus
from app.domain import part_evidence
from app.core.config import make_genai_client
from app.agent.live_gateway import INPUT_AUDIO_MIME, GeminiLiveVoiceGateway
from app.agent.session_registry import intake_sessions
from app.db.session import session_factory
from app.models import AgentEvent, WarrantyClaim
from app.models.enums import EventType, VoiceSessionStatus
from evals import audio as eval_audio
from evals.dataset import EvalCase

MAX_STEPS = 8
TURN_TIMEOUT_S = 30.0
CASE_TIMEOUT_S = 300.0  # hard cap per case; a hung case becomes a recorded error, not a 10-minute stall
VAD_GRACE_S = 6.0  # audio: if no response this long after speech ends, send audio_stream_end
QUIET_S = 1.2  # wait for the model to stay quiet before the scripted mechanic speaks again
CHUNK_MS = 100


@dataclass
class TurnRecord:
    slot: str
    text: str
    source: str
    sent_at: float
    speech_end_at: float
    first_agent_audio_ms: int | None = None
    vad_fallback: bool = False
    timed_out: bool = False


@dataclass
class CaseRun:
    case_id: str
    language: str
    tags: list[str]
    mode: str
    snr_db: float | None
    noise: str | None
    noise_source: str | None = None
    session_id: str | None = None
    error: str | None = None
    duration_s: float = 0.0
    turns: list[TurnRecord] = field(default_factory=list)
    draft: dict = field(default_factory=dict)
    claim: dict | None = None
    tool_calls: list[dict] = field(default_factory=list)
    transcript: list[dict] = field(default_factory=list)
    events: dict[str, int] = field(default_factory=dict)
    premature_submit_attempts: int = 0
    duplicate_signalled: bool = False
    gateway_turn_latency_ms: list[int] = field(default_factory=list)
    usage: dict[str, int] = field(default_factory=dict)
    estimated_cost_inr: str = "0"

    def to_dict(self) -> dict:
        return asdict(self)


class RecordingWebSocket:
    """Stands in for the device: timestamps everything the gateway sends."""

    def __init__(self) -> None:
        self.audio_times: list[float] = []
        self.messages: list[tuple[float, dict]] = []
        self.turn_complete = asyncio.Event()
        self.model_active_at: float = 0.0

    async def send_text(self, text: str) -> None:
        now = time.perf_counter()
        msg = json.loads(text)
        self.messages.append((now, msg))
        if msg.get("type") in ("transcript", "tool_call", "tool_result"):
            self.model_active_at = now
        if msg.get("type") == "turn_complete":
            self.turn_complete.set()

    async def send_bytes(self, data: bytes) -> None:
        now = time.perf_counter()
        self.audio_times.append(now)
        self.model_active_at = now


ConnectFactory = Callable[[types.LiveConnectConfig], Any]  # returns an async context manager yielding a Live session


def gemini_connect_factory(settings) -> ConnectFactory:
    from google import genai

    client = make_genai_client(settings, live=True)

    def connect(config: types.LiveConnectConfig):
        return client.aio.live.connect(model=settings.gemini_live_model, config=config)

    return connect


async def run_case_live(
    case: EvalCase,
    *,
    mode: str,
    settings,
    connect: ConnectFactory,
    snr_db: float | None = None,
    noise_profile: str = "workshop_mix",
    pace: float = 1.0,
    seed: int = 7,
) -> CaseRun:
    run = CaseRun(case.id, case.language, case.tags, mode, snr_db if mode == "audio" else None, noise_profile if mode == "audio" and snr_db is not None else None)
    started = time.perf_counter()
    intake = await intake_sessions.open(case.mechanic, channel=f"eval-{mode}")
    run.session_id = str(intake.session_id)
    ws = RecordingWebSocket()
    gw = GeminiLiveVoiceGateway(ws, intake, settings)  # type: ignore[arg-type]
    intake.workflow.add_listener(gw._on_draft_change)

    try:
        async with connect(gw._live_config()) as live:
            receiver = asyncio.create_task(_receive_loop(live, gw))
            try:
                await asyncio.wait_for(
                    _converse(case, run, live, gw, ws, mode, settings, snr_db, noise_profile, pace, seed), CASE_TIMEOUT_S
                )
            finally:
                receiver.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await receiver
    except Exception as exc:  # a failed case is a data point, not a crash
        run.error = f"{exc.__class__.__name__}: {exc}"[:500]
    finally:
        run.duration_s = round(time.perf_counter() - started, 2)
        run.usage = dict(gw.usage_by_modality)
        run.estimated_cost_inr = str(gw.estimated_cost_inr())
        await gw._persist_metrics()
        run.draft = intake.workflow.draft.to_public_dict()
        _collect_ws(run, ws)
        await intake_sessions.close(intake.session_id, VoiceSessionStatus.COMPLETED)
        await _collect_db(run, intake.session_id)
    return run


async def _receive_loop(live, gw: GeminiLiveVoiceGateway) -> None:
    while True:
        received = 0
        async for message in live.receive():
            received += 1
            await gw._handle_server_message(live, message)
        if received == 0:
            return


async def _converse(case, run, live, gw, ws, mode, settings, snr_db, noise_profile, pace, seed) -> None:
    pending = list(enumerate(case.turns, start=1))
    used_fallback, used_evidence, confirms = False, False, 0

    async def send(slot: str, text: str) -> TurnRecord:
        ws.turn_complete.clear()
        if mode == "text":
            now = time.perf_counter()
            rec = TurnRecord(slot, text, "text", now, now)
            gw._user_input_since_turn = True
            gw._last_user_activity = now
            gw._mechanic_buffer.append(text)
            await live.send_client_content(turns=types.Content(role="user", parts=[types.Part(text=text)]), turn_complete=True)
        else:
            speech, src = await eval_audio.speech_for(case.id, slot, text, case.mechanic, settings)
            audio, speech_end, noise_src = eval_audio.build_turn_audio(speech, snr_db, noise_profile, seed=seed)
            run.noise_source = noise_src
            rec = TurnRecord(slot, text, src, time.perf_counter(), 0.0)
            chunk = int(eval_audio.LIVE_INPUT_RATE * CHUNK_MS / 1000)
            for i in range(0, len(audio), chunk):
                await live.send_realtime_input(audio=types.Blob(data=eval_audio.to_pcm16_bytes(audio[i : i + chunk]), mime_type=INPUT_AUDIO_MIME))
                gw._user_input_since_turn = True
                if i <= speech_end < i + chunk:
                    rec.speech_end_at = time.perf_counter()
                await asyncio.sleep(CHUNK_MS / 1000 / pace)
            if not rec.speech_end_at:
                rec.speech_end_at = time.perf_counter()
        run.turns.append(rec)
        return rec

    async def wait_for_turn(rec: TurnRecord) -> None:
        deadline = TURN_TIMEOUT_S
        if mode == "audio":
            try:
                await asyncio.wait_for(ws.turn_complete.wait(), VAD_GRACE_S)
            except asyncio.TimeoutError:
                if ws.model_active_at < rec.speech_end_at:  # model never started: VAD did not close the turn
                    rec.vad_fallback = True
                    await live.send_realtime_input(audio_stream_end=True)
                deadline = TURN_TIMEOUT_S - VAD_GRACE_S
        try:
            await asyncio.wait_for(ws.turn_complete.wait(), deadline)
        except asyncio.TimeoutError:
            rec.timed_out = True
        # Let tool chains / follow-up speech finish.
        while time.perf_counter() - ws.model_active_at < QUIET_S:
            await asyncio.sleep(0.2)
        after = [t for t in ws.audio_times if t > rec.speech_end_at]
        rec.first_agent_audio_ms = int((after[0] - rec.speech_end_at) * 1000) if after else None

    n, text = pending.pop(0)
    await wait_for_turn(await send(f"turn{n}", text))
    for _ in range(MAX_STEPS):
        draft = gw.intake.workflow.draft
        if draft.status in (DraftStatus.SUBMITTED, DraftStatus.BLOCKED_DUPLICATE) or _duplicate_seen(ws):
            break
        if draft.status == DraftStatus.AWAITING_CONFIRMATION and confirms < 2:
            confirms += 1
            await wait_for_turn(await send("confirm", case.confirm))
        elif pending:
            n, text = pending.pop(0)
            await wait_for_turn(await send(f"turn{n}", text))
        elif draft.evidence_missing() and not used_evidence:
            # The scripted mechanic answers the supplier's part checks in one sentence.
            used_evidence = True
            text = case.oracle.get("evidence_turn") or part_evidence.sample_sentence(draft.evidence_missing())
            await wait_for_turn(await send("evidence", text))
        elif not used_fallback:
            used_fallback = True
            await wait_for_turn(await send("fallback", case.fallback))
        else:
            break


def _duplicate_seen(ws: RecordingWebSocket) -> bool:
    for _, msg in ws.messages:
        if msg.get("type") == "tool_result":
            result = msg.get("result") or {}
            if result.get("is_duplicate") or result.get("reason") == "DUPLICATE_CLAIM":
                return True
    return False


def _collect_ws(run: CaseRun, ws: RecordingWebSocket) -> None:
    buffers: dict[str, list[str]] = {"mechanic": [], "agent": []}
    for _, msg in ws.messages:
        kind = msg.get("type")
        if kind == "tool_call":
            run.tool_calls.append({"name": msg["name"], "args": msg.get("args", {})})
        elif kind == "tool_result" and run.tool_calls:
            run.tool_calls[-1]["result"] = msg.get("result")
        elif kind == "transcript":
            buffers[msg["role"]].append(msg["text"])
        elif kind == "turn_complete":
            for role in ("mechanic", "agent"):
                if buffers[role]:
                    run.transcript.append({"role": role, "text": "".join(buffers[role]).strip()})
                    buffers[role] = []
            if msg.get("latency_ms") is not None:
                run.gateway_turn_latency_ms.append(msg["latency_ms"])
    for role in ("mechanic", "agent"):
        if buffers[role]:
            run.transcript.append({"role": role, "text": "".join(buffers[role]).strip()})
    run.duplicate_signalled = _duplicate_seen(ws)


async def _collect_db(run: CaseRun, session_id: uuid.UUID) -> None:
    # Hand-off: a filed claim goes to the recovery agent. The voice evals measure intake, so the recovery step
    # uses the deterministic planner here (recovery decisions have their own eval: evals/recovery_eval.py).
    from app.recovery.agent import RecoveryAgent

    async with session_factory()() as db:
        filed = (await db.execute(select(WarrantyClaim).where(
            WarrantyClaim.voice_session_id == session_id, WarrantyClaim.status == "FILED"))).scalar_one_or_none()
        number = filed.claim_number if filed else None
    if number:
        await RecoveryAgent(planner_kind="rules").run(number)
    async with session_factory()() as db:
        claim = (
            await db.execute(
                select(WarrantyClaim).options(selectinload(WarrantyClaim.recovery)).where(WarrantyClaim.voice_session_id == session_id)
            )
        ).scalar_one_or_none()
        if claim:
            run.claim = {
                "claim_number": claim.claim_number,
                "status": claim.status,
                "odometer_km": claim.odometer_km,
                "exception_reasons": claim.exception_reasons,
                "claim_amount": str(claim.claim_amount),
                "recoverable_amount": str(claim.recovery.recoverable_amount) if claim.recovery else None,
            }
        events = (await db.execute(select(AgentEvent).where(AgentEvent.voice_session_id == session_id))).scalars().all()
        for e in events:
            run.events[e.event_type] = run.events.get(e.event_type, 0) + 1
            if e.event_type == EventType.SUBMISSION_BLOCKED.value and "has not responded" in e.message:
                run.premature_submit_attempts += 1


async def run_case_oracle(case: EvalCase) -> CaseRun:
    """Deterministic reference agent: proves dataset expectations match the rules and the scorer."""
    run = CaseRun(case.id, case.language, case.tags, "oracle", None, None)
    started = time.perf_counter()
    intake = await intake_sessions.open(case.mechanic, channel="eval-oracle")
    run.session_id = str(intake.session_id)
    ex, wf = case.expected, intake.workflow
    try:
        wf.register_mechanic_turn()
        await intake.executor.execute(
            "capture_claim_details",
            {
                "vehicle_identifier": ex.registration_number,
                "part_description": ex.part_name,
                "odometer_km": ex.odometer_km,
                "failure_description": case.oracle.get("failure_description", "failure"),
                "cause_category": ex.cause_categories[0],
                "spoken_language": case.language,
                "extraction_confidence": 0.95,
            },
        )
        # The supplier's part checks: answered from the case, or typical answers for a genuine failure.
        required = wf.draft.evidence_required
        if required:
            answers = case.oracle.get("evidence") or {}
            await intake.executor.execute("capture_claim_details", {"part_evidence": [
                {"item": i["key"], "value": answers.get(i["key"]) or part_evidence.SAMPLE_ANSWERS.get(i["key"], "checked")} for i in required]})
        readback = await intake.executor.execute("prepare_claim_readback", {})
        run.tool_calls.append({"name": "prepare_claim_readback", "result": readback})
        if readback.get("blocked"):
            run.duplicate_signalled = True
        elif readback.get("ready"):
            wf.register_mechanic_turn()
            result = await intake.executor.execute(
                "submit_warranty_claim", {"readback_token": readback["readback_token"], "mechanic_confirmed": True}
            )
            run.tool_calls.append({"name": "submit_warranty_claim", "result": result})
    except Exception as exc:
        run.error = f"{exc.__class__.__name__}: {exc}"
    run.duration_s = round(time.perf_counter() - started, 3)
    run.draft = wf.draft.to_public_dict()
    await intake_sessions.close(intake.session_id, VoiceSessionStatus.COMPLETED)
    await _collect_db(run, intake.session_id)
    return run
