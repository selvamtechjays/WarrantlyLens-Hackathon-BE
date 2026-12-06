"""Gateway behaviour with simulated Gemini Live server messages (no network)."""

import json

from app.domain.part_evidence import sample_for
import pytest
from google.genai import types

from app.agent.live_gateway import GeminiLiveVoiceGateway
from app.agent.session_registry import intake_sessions
from app.core.config import get_settings
from app.models.enums import VoiceSessionStatus

pytestmark = pytest.mark.asyncio


class FakeWebSocket:
    def __init__(self):
        self.json: list[dict] = []
        self.audio: list[bytes] = []

    async def send_text(self, text):
        self.json.append(json.loads(text))

    async def send_bytes(self, data):
        self.audio.append(data)


class FakeLive:
    def __init__(self):
        self.tool_responses: list = []

    async def send_tool_response(self, function_responses):
        self.tool_responses.append(function_responses)


def heard(text):
    return types.LiveServerMessage(server_content=types.LiveServerContent(input_transcription=types.Transcription(text=text)))


def call(name, **args):
    return types.LiveServerMessage(
        tool_call=types.LiveServerToolCall(function_calls=[types.FunctionCall(id=f"id-{name}", name=name, args=args)])
    )


def speak(text):
    return types.LiveServerMessage(
        server_content=types.LiveServerContent(
            model_turn=types.Content(role="model", parts=[types.Part(inline_data=types.Blob(data=b"\x00\x01", mime_type="audio/pcm"))]),
            output_transcription=types.Transcription(text=text),
        )
    )


TURN_COMPLETE = types.LiveServerMessage(server_content=types.LiveServerContent(turn_complete=True))


def last_result(live: FakeLive) -> dict:
    return live.tool_responses[-1][0].response["result"]


async def test_voice_flow_enforces_confirmation_between_turns(client):
    intake = await intake_sessions.open("M-101", channel="voice")
    ws, live = FakeWebSocket(), FakeLive()
    gw = GeminiLiveVoiceGateway(ws, intake, get_settings())
    intake.workflow.add_listener(gw._on_draft_change)
    h = gw._handle_server_message

    # Turn 1: mechanic reports, agent captures and reads back.
    await h(live, heard("Starter motor replace pannen TN09AB1234, 42,000 illa 43,000 km, worn out"))
    await h(live, call("capture_claim_details", vehicle_identifier="TN09AB1234", part_description="starter motor",
                       odometer_km=43000, failure_description="Worn out", cause_category="PREMATURE_WEAR",
                       spoken_language="Tanglish", extraction_confidence=0.9, part_evidence=sample_for("STARTER_MOTOR")))
    await h(live, call("prepare_claim_readback"))
    token = last_result(live)["readback_token"]
    # Model tries to file in the same turn without the mechanic answering: must be blocked.
    await h(live, call("submit_warranty_claim", readback_token=token, mechanic_confirmed=True))
    assert last_result(live)["filed"] is False
    await h(live, speak("Starter motor, 43,000 km, worn out. Correct?"))
    await h(live, TURN_COMPLETE)

    # Turn 2: mechanic says yes, agent files.
    await h(live, heard("Aama correct"))
    await h(live, call("submit_warranty_claim", readback_token=token, mechanic_confirmed=True))
    result = last_result(live)
    assert result["filed"] is True and result["claim_number"] == "W-2041"
    await h(live, speak("Claim W-2041 filed."))
    await h(live, TURN_COMPLETE)

    kinds = [m["type"] for m in ws.json]
    assert {"transcript", "tool_call", "tool_result", "claim_draft", "turn_complete"} <= set(kinds)
    assert ws.audio, "agent audio must be forwarded to the device"
    assert gw.turn_count == 2
    await intake_sessions.close(intake.session_id, VoiceSessionStatus.COMPLETED)

    events = (await client.get("/dashboard/events", params={"limit": 200})).json()
    types_seen = {e["event_type"] for e in events}
    assert {"MECHANIC_UTTERANCE", "AGENT_UTTERANCE", "TOOL_INVOKED", "CLAIM_FILED", "SUBMISSION_BLOCKED"} <= types_seen
