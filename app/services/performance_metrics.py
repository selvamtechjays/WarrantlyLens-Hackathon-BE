"""Per-claim cost and latency measurement (percentiles), computed from the audit trail and sessions."""

from __future__ import annotations

import math
from datetime import timezone
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models import AgentEvent, VoiceSession, WarrantyClaim
from app.models.enums import EventType


def percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    k = (len(ordered) - 1) * pct / 100
    lo, hi = math.floor(k), math.ceil(k)
    if lo == hi:
        return round(float(ordered[int(k)]), 1)
    return round(float(ordered[lo] + (ordered[hi] - ordered[lo]) * (k - lo)), 1)


def distribution(values: list[float]) -> dict:
    return {
        "count": len(values),
        "mean": round(sum(values) / len(values), 1) if values else None,
        "p50": percentile(values, 50),
        "p90": percentile(values, 90),
        "p95": percentile(values, 95),
        "max": round(max(values), 1) if values else None,
    }


def _aware(dt):
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


async def performance_report(db: AsyncSession, channel: str | None = None) -> dict:
    sessions_stmt = select(VoiceSession)
    if channel:
        sessions_stmt = sessions_stmt.where(VoiceSession.channel == channel)
    sessions = list((await db.execute(sessions_stmt)).scalars().all())
    session_ids = {s.id for s in sessions}

    events = list(
        (
            await db.execute(
                select(AgentEvent).where(
                    AgentEvent.event_type.in_([EventType.TURN_COMPLETED.value, EventType.TOOL_INVOKED.value]),
                    AgentEvent.latency_ms.is_not(None),
                )
            )
        ).scalars().all()
    )
    events = [e for e in events if e.voice_session_id in session_ids]
    turn_latency = [e.latency_ms for e in events if e.event_type == EventType.TURN_COMPLETED.value]
    tools: dict[str, list[float]] = {}
    for e in events:
        if e.event_type == EventType.TOOL_INVOKED.value:
            tools.setdefault(e.tool_name or "unknown", []).append(e.latency_ms)

    claims = {c.voice_session_id: c for c in (await db.execute(select(WarrantyClaim))).scalars().all() if c.voice_session_id}
    per_claim = []
    for s in sessions:
        claim = claims.get(s.id)
        if not claim:
            continue
        per_claim.append(
            {
                "claim_number": claim.claim_number,
                "channel": s.channel,
                "language": claim.spoken_language,
                "status": claim.status,
                "seconds_to_file": round((_aware(claim.created_at) - _aware(s.started_at)).total_seconds(), 1),
                "turns": s.turn_count,
                "avg_turn_latency_ms": round(s.total_turn_latency_ms / s.turn_count) if s.turn_count else None,
                "input_tokens": s.input_tokens,
                "output_tokens": s.output_tokens,
                "estimated_cost_inr": str(s.estimated_cost_inr),
            }
        )

    costs = [float(p["estimated_cost_inr"]) for p in per_claim]
    settings = get_settings()
    return {
        "scope": {"channel": channel or "all", "sessions": len(sessions), "claims": len(per_claim)},
        "turn_latency_ms": distribution(turn_latency),
        "tool_latency_ms": {name: distribution(vals) for name, vals in sorted(tools.items())},
        "seconds_to_file_claim": distribution([p["seconds_to_file"] for p in per_claim]),
        "turns_per_claim": distribution([p["turns"] for p in per_claim]),
        "cost_per_claim_inr": distribution(costs),
        "cost_basis": {
            "method": "Gemini Live usage metadata (per modality) x configured USD rates x USD/INR",
            "usd_per_mtok": {
                "text_input": str(settings.gemini_text_input_cost_per_mtok),
                "audio_input": str(settings.gemini_audio_input_cost_per_mtok),
                "text_output": str(settings.gemini_text_output_cost_per_mtok),
                "audio_output": str(settings.gemini_audio_output_cost_per_mtok),
            },
            "usd_to_inr": str(settings.usd_to_inr),
        },
        "claims": per_claim,
    }


def estimate_cost_inr(usage: dict[str, int]) -> Decimal:
    """usage keys: text_in, audio_in, text_out, audio_out (token counts)."""
    s = get_settings()
    usd = (
        Decimal(usage.get("text_in", 0)) * s.gemini_text_input_cost_per_mtok
        + Decimal(usage.get("audio_in", 0)) * s.gemini_audio_input_cost_per_mtok
        + Decimal(usage.get("text_out", 0)) * s.gemini_text_output_cost_per_mtok
        + Decimal(usage.get("audio_out", 0)) * s.gemini_audio_output_cost_per_mtok
    ) / Decimal(1_000_000)
    return (usd * s.usd_to_inr).quantize(Decimal("0.0001"))
