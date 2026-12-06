"""Gemini Live Voice Gateway.

Bridges a mechanic's device WebSocket to a Gemini Live API session:

    device mic (PCM16 16 kHz) ──▶ gateway ──▶ Gemini Live (audio + function calling)
    device speaker (PCM16 24 kHz) ◀── gateway ◀── Gemini Live audio
                                         │
                                         └──▶ ToolExecutor ──▶ WarrantyClaimIntakeWorkflow ──▶ PostgreSQL

Device protocol (client -> server):
    binary frame                     raw PCM16 mono 16 kHz audio chunk
    {"type": "text", "text": "..."}  typed utterance (testing / noisy fallback)
    {"type": "confirm"}              mechanic tapped Confirm on the read-back
    {"type": "audio_stream_end"}     mic paused
    {"type": "end"}                  end the session

Server -> client:
    binary frame                     raw PCM16 mono 24 kHz agent speech
    {"type": "session_started" | "transcript" | "claim_draft" | "tool_call" | "tool_result"
            | "interrupted" | "turn_complete" | "notification" | "error" | "session_ended", ...}
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from decimal import Decimal
from typing import Any

from fastapi import WebSocket, WebSocketDisconnect
from google import genai
from google.genai import types

from app.agent.claim_draft import ClaimDraft
from app.agent.session_registry import IntakeSession
from app.core.config import Settings, gemini_configured, make_genai_client
from app.core.event_bus import event_bus, mechanic_topic
from app.models.enums import EventActor, EventType
from app.services.audit_trail import record_event
from app.services.performance_metrics import estimate_cost_inr

logger = logging.getLogger(__name__)

INPUT_AUDIO_MIME = "audio/pcm;rate=16000"


class GeminiLiveVoiceGateway:
    def __init__(self, websocket: WebSocket, intake: IntakeSession, settings: Settings) -> None:
        self.ws = websocket
        self.intake = intake
        self.settings = settings
        self._send_lock = asyncio.Lock()

        # Turn tracking.
        self._model_turn_open = False
        self._user_input_since_turn = False
        self._last_user_activity: float | None = None
        self._first_audio_latency_ms: int | None = None
        self._mechanic_buffer: list[str] = []
        self._agent_buffer: list[str] = []

        # Session metrics.
        self.turn_count = 0
        self.total_latency_ms = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.usage_by_modality: dict[str, int] = {"text_in": 0, "audio_in": 0, "text_out": 0, "audio_out": 0}
        self.usage_messages = 0

    def _accumulate_usage(self, usage: types.UsageMetadata) -> None:
        """Live API sends usage per model turn; prompt tokens include the re-processed context, as billed."""
        self.usage_messages += 1
        prompt = usage.prompt_token_count or 0
        response = usage.response_token_count or 0
        self.input_tokens += prompt
        self.output_tokens += response

        def split(details, total: int, prefix: str) -> None:
            audio = sum(d.token_count or 0 for d in (details or []) if d.modality == types.MediaModality.AUDIO)
            if details:
                self.usage_by_modality[f"audio_{prefix}"] += audio
                self.usage_by_modality[f"text_{prefix}"] += max(total - audio, 0)
            else:  # no breakdown: assume audio for a native-audio session (conservative, higher rate)
                self.usage_by_modality[f"audio_{prefix}"] += total

        split(usage.prompt_tokens_details, prompt, "in")
        split(usage.response_tokens_details, response, "out")

    # ------------------------------------------------------------------ config

    def _live_config(self) -> types.LiveConnectConfig:
        return types.LiveConnectConfig(
            response_modalities=[types.Modality.AUDIO],
            system_instruction=self.intake.instruction,
            tools=[types.Tool(function_declarations=[types.FunctionDeclaration(**d) for d in self.intake.declarations])],
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=self.settings.gemini_voice_name)
                )
            ),
            input_audio_transcription=types.AudioTranscriptionConfig(),
            output_audio_transcription=types.AudioTranscriptionConfig(),
            context_window_compression=types.ContextWindowCompressionConfig(sliding_window=types.SlidingWindow()),
            # Barge-in: the speaker's voice cuts the agent off at once; a short prefix keeps clicks and bay noise out,
            # a short silence ends the turn for a sub-second reply.
            realtime_input_config=types.RealtimeInputConfig(
                automatic_activity_detection=types.AutomaticActivityDetection(
                    start_of_speech_sensitivity=types.StartSensitivity.START_SENSITIVITY_HIGH,
                    end_of_speech_sensitivity=types.EndSensitivity.END_SENSITIVITY_HIGH,
                    prefix_padding_ms=200,
                    silence_duration_ms=600,
                ),
                activity_handling=types.ActivityHandling.START_OF_ACTIVITY_INTERRUPTS,
            ),
        )

    # ------------------------------------------------------------------ io helpers

    async def _send_json(self, payload: dict) -> None:
        async with self._send_lock:
            with contextlib.suppress(Exception):
                await self.ws.send_text(json.dumps(payload, default=str))

    async def _send_audio(self, data: bytes) -> None:
        async with self._send_lock:
            with contextlib.suppress(Exception):
                await self.ws.send_bytes(data)

    async def _on_draft_change(self, draft: ClaimDraft) -> None:
        await self._send_json({"type": "claim_draft", "draft": draft.to_public_dict()})

    # ------------------------------------------------------------------ run

    async def run(self) -> None:
        if not gemini_configured(self.settings):
            await self._send_json({"type": "error", "message": "GEMINI_API_KEY is not configured on the server"})
            return

        self.intake.workflow.add_listener(self._on_draft_change)
        client = make_genai_client(self.settings, live=True)
        async with client.aio.live.connect(model=self.settings.gemini_live_model, config=self._live_config()) as live:
            await self._send_json(
                {
                    "type": "session_started",
                    "session_id": str(self.intake.session_id),
                    "mechanic": self.intake.display_name,
                    "role": self.intake.role,
                    "input_audio": INPUT_AUDIO_MIME,
                    "output_audio": "audio/pcm;rate=24000",
                }
            )
            topic = mechanic_topic(self.intake.mechanic.id) if self.intake.mechanic else f"session:{self.intake.session_id}"
            async with event_bus.subscribe(topic) as notifications:
                tasks = {
                    asyncio.create_task(self._pump_device_to_gemini(live), name="device->gemini"),
                    asyncio.create_task(self._pump_gemini_to_device(live), name="gemini->device"),
                    asyncio.create_task(self._pump_notifications(live, notifications), name="notifications"),
                }
                done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in pending:
                    task.cancel()
                for task in pending:
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await task
                for task in done:
                    exc = task.exception()
                    if exc and not isinstance(exc, WebSocketDisconnect):
                        raise exc
        await self._persist_metrics()

    # ------------------------------------------------------------------ device -> gemini

    async def _pump_device_to_gemini(self, live: Any) -> None:
        while True:
            message = await self.ws.receive()
            if message["type"] == "websocket.disconnect":
                return
            if message.get("bytes"):
                self._user_input_since_turn = True
                await live.send_realtime_input(audio=types.Blob(data=message["bytes"], mime_type=INPUT_AUDIO_MIME))
                continue
            if not message.get("text"):
                continue
            try:
                payload = json.loads(message["text"])
            except json.JSONDecodeError:
                await self._send_json({"type": "error", "message": "Invalid JSON frame"})
                continue
            kind = payload.get("type")
            if kind == "text" and payload.get("text"):
                text = str(payload["text"])
                self._user_input_since_turn = True
                self._last_user_activity = time.perf_counter()
                self._mechanic_buffer.append(text)
                await self._send_json({"type": "transcript", "role": "mechanic", "text": text, "final": True})
                await live.send_client_content(turns=types.Content(role="user", parts=[types.Part(text=text)]), turn_complete=True)
            elif kind == "confirm":
                outcome = await self.intake.workflow.register_ui_confirmation()
                if outcome.get("accepted"):
                    self._user_input_since_turn = True
                    self._last_user_activity = time.perf_counter()
                    await live.send_client_content(
                        turns=types.Content(role="user", parts=[types.Part(text="Yes, correct. (Confirmed on screen.)")]),
                        turn_complete=True,
                    )
                else:
                    await self._send_json({"type": "error", "message": outcome.get("reason")})
            elif kind == "audio_stream_end":
                await live.send_realtime_input(audio_stream_end=True)
            elif kind == "end":
                return

    # ------------------------------------------------------------------ gemini -> device

    async def _pump_gemini_to_device(self, live: Any) -> None:
        while True:
            received = 0
            async for message in live.receive():
                received += 1
                await self._handle_server_message(live, message)
            if received == 0:  # upstream closed
                return

    def _begin_model_turn(self) -> None:
        if self._model_turn_open:
            return
        self._model_turn_open = True
        self._first_audio_latency_ms = None
        if self._user_input_since_turn:
            # The mechanic spoke (or typed / tapped) before this model turn: count it as a mechanic turn.
            self.intake.workflow.register_mechanic_turn()
            self._user_input_since_turn = False

    async def _flush_mechanic_utterance(self) -> None:
        if not self._mechanic_buffer:
            return
        text = "".join(self._mechanic_buffer).strip()
        self._mechanic_buffer.clear()
        if text:
            await record_event(
                EventType.MECHANIC_UTTERANCE, EventActor.MECHANIC, text, voice_session_id=self.intake.session_id
            )

    async def _handle_server_message(self, live: Any, message: types.LiveServerMessage) -> None:
        if message.usage_metadata:
            self._accumulate_usage(message.usage_metadata)

        if message.go_away:
            logger.info("Gemini Live go_away: %s", message.go_away.time_left)
            await self._send_json({"type": "notification", "message": "Voice session will reconnect shortly"})

        content = message.server_content
        if content:
            if content.input_transcription and content.input_transcription.text:
                fragment = content.input_transcription.text
                self._mechanic_buffer.append(fragment)
                self._user_input_since_turn = True
                self._last_user_activity = time.perf_counter()
                await self._send_json({"type": "transcript", "role": "mechanic", "text": fragment, "final": False})

            if content.model_turn and content.model_turn.parts:
                self._begin_model_turn()
                for part in content.model_turn.parts:
                    if part.inline_data and part.inline_data.data:
                        if self._first_audio_latency_ms is None and self._last_user_activity is not None:
                            self._first_audio_latency_ms = int((time.perf_counter() - self._last_user_activity) * 1000)
                        await self._send_audio(part.inline_data.data)

            if content.output_transcription and content.output_transcription.text:
                self._begin_model_turn()
                fragment = content.output_transcription.text
                self._agent_buffer.append(fragment)
                await self._send_json({"type": "transcript", "role": "agent", "text": fragment, "final": False})

            if content.interrupted:
                await self._on_interrupted()

            if content.turn_complete:
                await self._complete_turn()

        if message.tool_call and message.tool_call.function_calls:
            self._begin_model_turn()
            await self._flush_mechanic_utterance()
            responses = []
            for call in message.tool_call.function_calls:
                await self._send_json({"type": "tool_call", "name": call.name, "args": call.args or {}})
                result = await self.intake.executor.execute(call.name, call.args or {})
                await self._send_json({"type": "tool_result", "name": call.name, "result": result})
                responses.append(types.FunctionResponse(id=call.id, name=call.name, response={"result": result}))
            await live.send_tool_response(function_responses=responses)

    async def _on_interrupted(self) -> None:
        """The speaker talked over the agent: stop its audio on the device and keep an honest record of what was cut."""
        await self._send_json({"type": "interrupted"})
        said = "".join(self._agent_buffer).strip()
        self._agent_buffer.clear()
        if said:
            await record_event(EventType.AGENT_UTTERANCE, EventActor.AGENT, f"{said} [interrupted]",
                               voice_session_id=self.intake.session_id)

    async def _complete_turn(self) -> None:
        await self._flush_mechanic_utterance()
        agent_text = "".join(self._agent_buffer).strip()
        self._agent_buffer.clear()
        latency = self._first_audio_latency_ms
        if agent_text:
            await record_event(EventType.AGENT_UTTERANCE, EventActor.AGENT, agent_text, voice_session_id=self.intake.session_id)
        if self._model_turn_open:
            self.turn_count += 1
            if latency is not None:
                self.total_latency_ms += latency
            await record_event(
                EventType.TURN_COMPLETED,
                EventActor.AGENT,
                f"Turn {self.turn_count} completed" + (f" (first audio {latency} ms)" if latency is not None else ""),
                voice_session_id=self.intake.session_id,
                latency_ms=latency,
            )
        await self._send_json({"type": "turn_complete", "latency_ms": latency})
        self._model_turn_open = False
        self._last_user_activity = None
        await self._persist_metrics()

    # ------------------------------------------------------------------ notifications

    async def _pump_notifications(self, live: Any, queue: asyncio.Queue) -> None:
        while True:
            note = await queue.get()
            await self._send_json(note)
            # Let the agent tell the mechanic about the manager's decision out loud.
            text = f"[System notification for the mechanic] {note.get('message')} Briefly tell the mechanic."
            await live.send_client_content(turns=types.Content(role="user", parts=[types.Part(text=text)]), turn_complete=True)

    # ------------------------------------------------------------------ metrics

    def estimated_cost_inr(self) -> Decimal:
        return estimate_cost_inr(self.usage_by_modality)

    async def _persist_metrics(self) -> None:
        await self.intake.workflow.persist_snapshot(
            turn_count=self.turn_count,
            total_turn_latency_ms=self.total_latency_ms,
            input_tokens=self.input_tokens,
            output_tokens=self.output_tokens,
            estimated_cost_inr=self.estimated_cost_inr(),
        )
