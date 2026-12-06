"""Dashboard KPIs: claims, autonomy, errors caught, latency, cost and recovered amounts."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models import AgentEvent, ApprovalRequest, SupplierRecovery, VoiceSession, WarrantyClaim
from app.models.enums import ApprovalStatus, ClaimStatus, EventType, RecoveryStatus


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


async def dashboard_summary(db: AsyncSession) -> dict:
    settings = get_settings()

    status_counts = dict((await db.execute(select(WarrantyClaim.status, func.count()).group_by(WarrantyClaim.status))).all())
    total_claims = sum(status_counts.values())

    claims = list((await db.execute(select(WarrantyClaim))).scalars().all())
    voice_claims = [c for c in claims if c.voice_session_id]
    auto_filed = [c for c in voice_claims if not c.exception_reasons]
    languages = sorted({c.spoken_language for c in claims if c.spoken_language})
    exceptions_caught = sum(1 for c in claims if c.exception_reasons)

    event_counts = dict(
        (
            await db.execute(
                select(AgentEvent.event_type, func.count())
                .where(
                    AgentEvent.event_type.in_(
                        [EventType.FIELD_CORRECTED.value, EventType.CLARIFICATION_REQUIRED.value, EventType.SUBMISSION_BLOCKED.value]
                    )
                )
                .group_by(AgentEvent.event_type)
            )
        ).all()
    )

    sessions = list((await db.execute(select(VoiceSession))).scalars().all())
    by_id = {s.id: s for s in sessions}
    durations = []
    for claim in voice_claims:
        session = by_id.get(claim.voice_session_id)
        if session:
            durations.append((_aware(claim.created_at) - _aware(session.started_at)).total_seconds())
    turns = sum(s.turn_count for s in sessions)
    latency_total = sum(s.total_turn_latency_ms for s in sessions)
    claim_sessions = [s for s in sessions if s.claim_id]
    total_cost = sum((s.estimated_cost_inr or Decimal(0) for s in claim_sessions), Decimal(0))

    recovery_rows = (
        await db.execute(
            select(SupplierRecovery.status, func.count(), func.coalesce(func.sum(SupplierRecovery.recoverable_amount), 0)).group_by(
                SupplierRecovery.status
            )
        )
    ).all()
    recoveries = {status: {"count": count, "amount": Decimal(str(amount))} for status, count, amount in recovery_rows}

    pending_approvals = (
        await db.execute(select(func.count()).select_from(ApprovalRequest).where(ApprovalRequest.status == ApprovalStatus.PENDING.value))
    ).scalar_one()

    def rec(status: RecoveryStatus, key: str):
        return recoveries.get(status.value, {"count": 0, "amount": Decimal(0)})[key]

    return {
        "currency": settings.currency,
        "claims": {
            "total": total_claims,
            "filed": status_counts.get(ClaimStatus.FILED.value, 0),
            "pending_review": status_counts.get(ClaimStatus.PENDING_REVIEW.value, 0),
            "rejected": status_counts.get(ClaimStatus.REJECTED.value, 0),
            "voided": status_counts.get(ClaimStatus.VOIDED.value, 0),
            "captured_by_voice": len(voice_claims),
        },
        "autonomy": {
            "handled_without_human_help": len(auto_filed),
            "share_handled_without_human_help": round(len(auto_filed) / len(voice_claims), 3) if voice_claims else None,
        },
        "errors_caught": {
            "total": exceptions_caught + sum(event_counts.values()),
            "claims_with_exceptions": exceptions_caught,
            "corrections_captured": event_counts.get(EventType.FIELD_CORRECTED.value, 0),
            "clarifications_requested": event_counts.get(EventType.CLARIFICATION_REQUIRED.value, 0),
            "submissions_blocked": event_counts.get(EventType.SUBMISSION_BLOCKED.value, 0),
        },
        "time_per_claim_seconds": round(sum(durations) / len(durations), 1) if durations else None,
        "languages_handled": languages,
        "latency": {
            "turns": turns,
            "average_first_audio_ms": round(latency_total / turns) if turns else None,
        },
        "cost": {
            "estimated_cost_per_claim_inr": str((total_cost / len(claim_sessions)).quantize(Decimal("0.01"))) if claim_sessions else None,
            "basis": "Gemini Live token usage x configured per-token rates (estimate)",
        },
        "supplier_recovery": {
            "pending_approval_count": rec(RecoveryStatus.PENDING_APPROVAL, "count"),
            "amount_recoverable": str(rec(RecoveryStatus.PENDING_APPROVAL, "amount")),
            "submitted_count": rec(RecoveryStatus.SUBMITTED_TO_SUPPLIER, "count"),
            "amount_submitted_to_suppliers": str(rec(RecoveryStatus.SUBMITTED_TO_SUPPLIER, "amount")),
            "rejected_count": rec(RecoveryStatus.REJECTED, "count"),
        },
        "pending_approvals": pending_approvals,
    }


async def latency_series(db: AsyncSession, limit: int = 30) -> list[dict]:
    stmt = (
        select(AgentEvent)
        .where(AgentEvent.event_type == EventType.TURN_COMPLETED.value, AgentEvent.latency_ms.is_not(None))
        .order_by(AgentEvent.id.desc())
        .limit(limit)
    )
    rows = list((await db.execute(stmt)).scalars().all())
    return [
        {"occurred_at": e.occurred_at.isoformat(), "voice_session_id": str(e.voice_session_id), "latency_ms": e.latency_ms}
        for e in reversed(rows)
    ]


async def tool_latency(db: AsyncSession) -> list[dict]:
    stmt = (
        select(AgentEvent.tool_name, func.count(), func.avg(AgentEvent.latency_ms), func.max(AgentEvent.latency_ms))
        .where(AgentEvent.event_type == EventType.TOOL_INVOKED.value)
        .group_by(AgentEvent.tool_name)
    )
    return [
        {"tool": name, "calls": calls, "avg_ms": round(float(avg or 0), 1), "max_ms": mx}
        for name, calls, avg, mx in (await db.execute(stmt)).all()
    ]
