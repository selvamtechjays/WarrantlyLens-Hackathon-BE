"""Offline tests for the eval harness: dataset, oracle, audio DSP, and the live runner against a
simulated Gemini Live session (scripted agent + energy-based VAD)."""

import asyncio

import numpy as np
import pytest
from google.genai import types

from app.core.config import get_settings
from evals import audio as eval_audio
from evals import runner as eval_runner
from evals.dataset import load_cases
from evals.report import render_markdown, summarize
from evals.scoring import score_case

pytestmark = pytest.mark.asyncio
CASES = {c.id: c for c in load_cases()}


class SimulatedAgentLive:
    """Mimics the Live API surface the runner uses. Behaves like a well-behaved agent that hears perfectly."""

    def __init__(self, case):
        self.case = case
        self.inbox: asyncio.Queue = asyncio.Queue()
        self.outbox: asyncio.Queue = asyncio.Queue()
        self.tool_results: asyncio.Queue = asyncio.Queue()
        self._voiced_chunks = 0
        self._silent_after_voice = 0

    async def __aenter__(self):
        self._task = asyncio.create_task(self._agent())
        return self

    async def __aexit__(self, *exc):
        self._task.cancel()

    async def send_client_content(self, turns, turn_complete=True):
        await self.inbox.put(turns.parts[0].text)

    async def send_realtime_input(self, audio=None, audio_stream_end=None, **_):
        if audio_stream_end:
            await self._end_of_speech()
            return
        samples = np.frombuffer(audio.data, dtype=np.int16).astype(np.float32) / 32768
        if eval_audio.rms(samples) > 0.02:
            self._voiced_chunks += 1
            self._silent_after_voice = 0
        elif self._voiced_chunks:
            self._silent_after_voice += 1
            if self._silent_after_voice == 5:  # 500 ms of silence closes the turn
                await self._end_of_speech()

    async def _end_of_speech(self):
        if self._voiced_chunks:
            self._voiced_chunks = 0
            await self.inbox.put("<audio>")

    async def send_tool_response(self, function_responses):
        await self.tool_results.put(function_responses[0].response["result"])

    async def receive(self):
        while True:
            msg = await self.outbox.get()
            yield msg
            if msg.server_content and msg.server_content.turn_complete:
                return

    async def _call(self, name, **args):
        await self.outbox.put(types.LiveServerMessage(tool_call=types.LiveServerToolCall(
            function_calls=[types.FunctionCall(id=name, name=name, args=args)])))
        return await self.tool_results.get()

    async def _say(self, text):
        await self.outbox.put(types.LiveServerMessage(
            server_content=types.LiveServerContent(
                model_turn=types.Content(role="model", parts=[types.Part(inline_data=types.Blob(data=b"\x00\x00" * 160, mime_type="audio/pcm"))]),
                output_transcription=types.Transcription(text=text)),
            usage_metadata=types.UsageMetadata(prompt_token_count=1000, response_token_count=200)))
        await self.outbox.put(types.LiveServerMessage(server_content=types.LiveServerContent(turn_complete=True)))

    @property
    def _evidence(self):
        from app.domain.part_evidence import sample_for

        category = {"Starter motor": "STARTER_MOTOR", "Clutch plate": "CLUTCH", "Alternator": "ELECTRICAL_CHARGING",
                    "Front brake pads": "BRAKES", "Fuel pump module": "FUEL_SYSTEM", "Engine control unit": "ELECTRONICS",
                    "Water pump": "COOLING"}.get(self.case.expected.part_name, "")
        return sample_for(category)

    async def _agent(self):
        ex, token, first = self.case.expected, None, True
        while True:
            await self.inbox.get()
            await asyncio.sleep(0.05)
            if first:
                first = False
                await self._call("capture_claim_details", vehicle_identifier=ex.registration_number, part_description=ex.part_name,
                                 odometer_km=ex.odometer_km, failure_description="as reported", cause_category=ex.cause_categories[0],
                                 spoken_language=self.case.language, extraction_confidence=0.9,
                                 part_evidence=self._evidence)
                readback = await self._call("prepare_claim_readback")
                if readback.get("blocked"):
                    await self._say("This is a duplicate; nothing new will be filed.")
                    continue
                token = readback["readback_token"]
                await self._say(readback["readback_script"])
            else:
                result = await self._call("submit_warranty_claim", readback_token=token, mechanic_confirmed=True)
                await self._say(result.get("confirmation_script", "done"))


def simulated_connect(case):
    return lambda config: SimulatedAgentLive(case)


async def test_dataset_is_valid():
    assert len(CASES) >= 20
    langs = {c.language for c in CASES.values()}
    assert {"Tanglish", "Hinglish", "Tamil", "Hindi", "English"} <= langs


async def test_oracle_passes_every_case(client):
    for case in CASES.values():
        row = score_case(case, await eval_runner.run_case_oracle(case))
        assert row["success"], (case.id, row)


@pytest.mark.parametrize("case_id", ["s1_tanglish_correction_demo", "s2_hinglish_duplicate_demo", "s3_english_out_of_warranty_demo"])
async def test_runner_text_mode_with_simulated_live(client, case_id, monkeypatch):
    monkeypatch.setattr(eval_runner, "QUIET_S", 0.3)
    case = CASES[case_id]
    run = await eval_runner.run_case_live(case, mode="text", settings=get_settings(), connect=simulated_connect(case))
    row = score_case(case, run)
    assert run.error is None
    assert row["success"], row
    assert row["first_audio_latency_ms"], "latency must be measured"
    assert float(row["estimated_cost_inr"]) > 0
    if case_id.startswith("s1"):
        assert run.claim["recoverable_amount"] == "4200.00"
        assert [t.slot for t in run.turns] == ["turn1", "confirm"]


async def test_runner_audio_mode_streams_and_vad_closes_turn(client, monkeypatch):
    monkeypatch.setattr(eval_runner, "QUIET_S", 0.3)
    sr = eval_audio.LIVE_INPUT_RATE
    tone = (0.3 * np.sin(2 * np.pi * 220 * np.arange(int(0.6 * sr)) / sr)).astype(np.float32)

    async def fake_speech(case_id, slot, text, mechanic, settings):
        return tone, "test-tone"

    monkeypatch.setattr(eval_audio, "speech_for", fake_speech)
    case = CASES["s1_tanglish_correction_demo"]
    run = await eval_runner.run_case_live(case, mode="audio", settings=get_settings(), connect=simulated_connect(case), snr_db=None, pace=20)
    row = score_case(case, run)
    assert row["success"], row
    assert row["vad_fallbacks"] == 0
    assert all(t.speech_end_at > t.sent_at for t in run.turns)


async def test_noisy_audio_without_vad_uses_stream_end_fallback(client, monkeypatch):
    monkeypatch.setattr(eval_runner, "QUIET_S", 0.3)
    monkeypatch.setattr(eval_runner, "VAD_GRACE_S", 0.5)
    sr = eval_audio.LIVE_INPUT_RATE
    tone = (0.3 * np.sin(2 * np.pi * 220 * np.arange(int(0.6 * sr)) / sr)).astype(np.float32)

    async def fake_speech(*_):
        return tone, "test-tone"

    monkeypatch.setattr(eval_audio, "speech_for", fake_speech)
    case = CASES["s3_english_out_of_warranty_demo"]
    # Loud continuous noise (0 dB): the simulated energy VAD never sees silence, like a real noisy bay.
    run = await eval_runner.run_case_live(case, mode="audio", settings=get_settings(), connect=simulated_connect(case),
                                          snr_db=0.0, noise_profile="compressor", pace=20)
    row = score_case(case, run)
    assert row["vad_fallbacks"] >= 1
    assert row["success"], row


async def test_snr_mixing_hits_target():
    sr = eval_audio.LIVE_INPUT_RATE
    speech = (0.3 * np.sin(2 * np.pi * 300 * np.arange(sr) / sr)).astype(np.float32)
    for snr in (20.0, 10.0, 5.0, 0.0):
        mixed, end, source = eval_audio.build_turn_audio(speech, snr, "workshop_mix", lead_s=0, tail_s=0)
        noise_part = mixed[:end] - speech
        measured = 20 * np.log10(eval_audio.active_rms(speech, sr) / eval_audio.rms(noise_part))
        assert abs(measured - snr) < 0.5, (snr, measured)
        assert source == "synthetic:workshop_mix"
    for profile in eval_audio.SYNTHETIC_PROFILES:
        assert len(eval_audio.synthetic_noise(profile, 1.0)) == sr


async def test_report_renders(client):
    case = CASES["s1_tanglish_correction_demo"]
    row = score_case(case, await eval_runner.run_case_oracle(case))
    md = render_markdown(summarize([row], {"run_id": "t", "cases": 1}), [row])
    assert "Headline by condition" in md and "oracle" in md
