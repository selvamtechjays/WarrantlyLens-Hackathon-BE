"""Gemini Live latency benchmark: model x thinking x region.

Measures time from the end of a user turn to the first audio byte (what the mechanic perceives), with and
without a tool round trip. Tool calls are answered instantly, so the numbers isolate the model and network.

  python -m evals.latency_bench
  python -m evals.latency_bench --models gemini-3.8-live --regions us-central1,asia-south1 --repeats 6
"""

from __future__ import annotations

import argparse
import asyncio
import statistics
import time

from google import genai
from google.genai import types

from app.core.config import get_settings

TOOL = types.Tool(function_declarations=[types.FunctionDeclaration(
    name="lookup_vehicle_build_record",
    description="Look up a vehicle by registration number.",
    parameters={"type": "OBJECT", "properties": {"vehicle_identifier": {"type": "STRING"}}, "required": ["vehicle_identifier"]},
)])
PLAIN = "Reply in one short sentence: the starter motor claim is noted."
WITH_TOOL = "Look up vehicle TN09AB1234 with the tool, then tell me its model in one short sentence."


def build_config(thinking: str) -> types.LiveConnectConfig:
    kwargs = {}
    if thinking == "off":
        kwargs["thinking_config"] = types.ThinkingConfig(thinking_budget=0)
    elif thinking == "low":
        kwargs["thinking_config"] = types.ThinkingConfig(thinking_budget=128)
    return types.LiveConnectConfig(
        response_modalities=[types.Modality.AUDIO],
        system_instruction="You are a fast, concise warranty assistant. Keep replies to one short sentence.",
        tools=[TOOL],
        **kwargs,
    )


async def one_turn(session, prompt: str) -> float | None:
    t0 = time.perf_counter()
    await session.send_client_content(turns=types.Content(role="user", parts=[types.Part(text=prompt)]), turn_complete=True)
    first_audio = None
    while True:
        async for msg in session.receive():
            if msg.tool_call:
                await session.send_tool_response(function_responses=[
                    types.FunctionResponse(id=fc.id, name=fc.name, response={"result": {"model": "Aurora Sedan", "found": True}})
                    for fc in msg.tool_call.function_calls])
            sc = msg.server_content
            if sc and sc.model_turn and first_audio is None:
                if any(p.inline_data for p in sc.model_turn.parts):
                    first_audio = (time.perf_counter() - t0) * 1000
            if sc and sc.turn_complete:
                return first_audio


async def bench(client: genai.Client, model: str, thinking: str, repeats: int) -> dict:
    plain, tool = [], []
    try:
        async with client.aio.live.connect(model=model, config=build_config(thinking)) as session:
            await one_turn(session, "Say ok.")  # warm-up
            for _ in range(repeats):
                for prompt, bucket in ((PLAIN, plain), (WITH_TOOL, tool)):
                    v = await asyncio.wait_for(one_turn(session, prompt), 45)
                    if v is not None:
                        bucket.append(v)
    except Exception as e:  # noqa: BLE001
        return {"error": f"{type(e).__name__}: {str(e)[:120]}"}
    med = lambda xs: round(statistics.median(xs)) if xs else None
    return {"plain_p50": med(plain), "plain_min": round(min(plain)) if plain else None,
            "tool_p50": med(tool), "tool_min": round(min(tool)) if tool else None, "n": len(plain) + len(tool)}


async def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--models", default="gemini-3.8-live,gemini-live-2.5-flash-native-audio")
    p.add_argument("--thinking", default="default,off,low")
    p.add_argument("--regions", default="")
    p.add_argument("--repeats", type=int, default=4)
    a = p.parse_args()
    s = get_settings()
    regions = a.regions.split(",") if a.regions else [s.google_cloud_live_location]
    print(f"{'region':<14}{'model':<38}{'thinking':<10}{'plain p50/min ms':<20}{'tool p50/min ms':<20}")
    for region in regions:
        client = genai.Client(vertexai=True, project=s.google_cloud_project, location=region)
        for model in a.models.split(","):
            for thinking in a.thinking.split(","):
                r = await bench(client, model, thinking, a.repeats)
                if "error" in r:
                    print(f"{region:<14}{model:<38}{thinking:<10}ERROR {r['error']}")
                else:
                    print(f"{region:<14}{model:<38}{thinking:<10}{str(r['plain_p50']) + ' / ' + str(r['plain_min']):<20}{str(r['tool_p50']) + ' / ' + str(r['tool_min']):<20}")


if __name__ == "__main__":
    asyncio.run(main())
