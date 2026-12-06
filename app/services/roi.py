"""ROI and unit economics: measured operating data + explicit, configurable assumptions -> projection at scale.

Everything under "measured" comes from the database (claims, audit events, voice sessions). Everything under
"assumptions" is a configurable input (Settings / .env, or query parameters) that a pilot workshop should replace
with its own numbers. The projection never mixes the two silently.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models import AgentEvent, SupplierRecovery, VoiceSession, WarrantyClaim
from app.models.enums import ClaimStatus, EventType, RecoveryStatus


def _r(x: Decimal | float, places: str = "0.01") -> str:
    return str(Decimal(str(x)).quantize(Decimal(places), rounding=ROUND_HALF_UP))


async def roi_report(
    db: AsyncSession,
    claims_per_month: int = 10_000,
    manual_minutes_per_claim: float | None = None,
    staff_cost_per_hour_inr: float | None = None,
) -> dict:
    s = get_settings()
    manual_min = manual_minutes_per_claim if manual_minutes_per_claim is not None else s.roi_manual_minutes_per_claim
    staff_rate = staff_cost_per_hour_inr if staff_cost_per_hour_inr is not None else s.roi_staff_cost_per_hour_inr

    # ---------------------------------------------------------------- measured
    status_counts = dict((await db.execute(select(WarrantyClaim.status, func.count()).group_by(WarrantyClaim.status))).all())
    voice_claims = (await db.execute(select(func.count()).select_from(WarrantyClaim).where(WarrantyClaim.voice_session_id.is_not(None)))).scalar_one()
    filed = status_counts.get(ClaimStatus.FILED.value, 0)
    review = status_counts.get(ClaimStatus.PENDING_REVIEW.value, 0)
    decided_by_manager = status_counts.get(ClaimStatus.REJECTED.value, 0)
    voided = status_counts.get(ClaimStatus.VOIDED.value, 0)

    async def count_events(event_type: EventType, like: str | None = None) -> int:
        stmt = select(func.count()).select_from(AgentEvent).where(AgentEvent.event_type == event_type.value)
        if like:
            stmt = stmt.where(AgentEvent.message.like(f"%{like}%"))
        return (await db.execute(stmt)).scalar_one()

    duplicates_blocked = await count_events(EventType.SUBMISSION_BLOCKED, "Duplicate")
    unsafe_submits_blocked = await count_events(EventType.SUBMISSION_BLOCKED, "Submission blocked")
    corrections = await count_events(EventType.FIELD_CORRECTED)

    sessions = [
        x for x in (await db.execute(select(VoiceSession).where(VoiceSession.claim_id.is_not(None)))).scalars().all()
        if x.estimated_cost_inr and x.estimated_cost_inr > 0
    ]
    seconds = [(x.ended_at - x.started_at).total_seconds() for x in sessions if x.ended_at and x.started_at]
    measured_cost = sum((x.estimated_cost_inr for x in sessions), Decimal(0)) / len(sessions) if sessions else None
    measured_seconds = sum(seconds) / len(seconds) if seconds else None

    recoveries = (
        await db.execute(
            select(func.count(), func.coalesce(func.sum(SupplierRecovery.recoverable_amount), 0)).where(
                SupplierRecovery.status.in_([RecoveryStatus.PENDING_APPROVAL.value, RecoveryStatus.SUBMITTED_TO_SUPPLIER.value])
            )
        )
    ).one()
    claims_total = filed + review + decided_by_manager
    avg_recoverable = Decimal(str(recoveries[1])) / claims_total if claims_total else Decimal(0)

    # ---------------------------------------------------------------- unit economics
    gemini_cost = measured_cost if measured_cost is not None else Decimal(str(s.roi_default_gemini_cost_per_claim_inr))
    voice_seconds = measured_seconds if measured_seconds is not None else s.roi_default_seconds_per_claim
    infra_per_claim = Decimal(str(s.roi_infra_cost_per_month_inr)) / max(claims_per_month, 1)
    cost_per_claim = gemini_cost + infra_per_claim
    manual_cost = Decimal(str(manual_min / 60 * staff_rate))
    agent_time_cost = Decimal(str(voice_seconds / 3600 * staff_rate))
    labour_saving = manual_cost - agent_time_cost
    recovery_uplift = avg_recoverable * Decimal(str(s.roi_recovery_capture_uplift))

    # ---------------------------------------------------------------- projection
    n = Decimal(claims_per_month)
    monthly_cost = cost_per_claim * n
    monthly_benefit = (labour_saving + recovery_uplift) * n
    hours_saved = (manual_min * 60 - voice_seconds) / 3600 * claims_per_month
    automation_rate = filed / claims_total if claims_total else None

    return {
        "measured": {
            "claims_processed": claims_total,
            "captured_by_voice": voice_claims,
            "auto_filed_no_human": filed,
            "held_for_human_review": review,
            "rejected_by_manager": decided_by_manager,
            "voided_by_undo": voided,
            "automation_rate": round(automation_rate, 3) if automation_rate is not None else None,
            "duplicates_blocked": duplicates_blocked,
            "unsafe_submissions_blocked": unsafe_submits_blocked,
            "spoken_corrections_captured": corrections,
            "recoverable_identified_inr": _r(recoveries[1]),
            "avg_gemini_cost_per_claim_inr": _r(measured_cost, "0.0001") if measured_cost is not None else None,
            "avg_voice_seconds_per_claim": round(measured_seconds, 1) if measured_seconds is not None else None,
            "sample_voice_sessions": len(sessions),
        },
        "assumptions": {
            "manual_minutes_per_claim": manual_min,
            "staff_cost_per_hour_inr": staff_rate,
            "infra_cost_per_month_inr": s.roi_infra_cost_per_month_inr,
            "recovery_capture_uplift": s.roi_recovery_capture_uplift,
            "gemini_cost_source": "measured voice sessions" if measured_cost is not None else "eval benchmark default",
            "note": "Assumptions are configurable (ROI_* settings or query parameters); replace with pilot workshop data.",
        },
        "unit_economics_per_claim_inr": {
            "gemini": _r(gemini_cost, "0.0001"),
            "infrastructure": _r(infra_per_claim, "0.0001"),
            "total_cost": _r(cost_per_claim, "0.0001"),
            "manual_processing_cost": _r(manual_cost),
            "labour_saving": _r(labour_saving),
            "supplier_recovery_uplift": _r(recovery_uplift),
            "labour_saving_to_cost_ratio": round(float(labour_saving / cost_per_claim), 1) if cost_per_claim else None,
            "note": "Headline ROI uses labour saving only; supplier recovery uplift is upside and depends on the "
                    "recovery_capture_uplift assumption and on how many claims are supplier-recoverable.",
        },
        "projection_per_month": {
            "claims": claims_per_month,
            "platform_cost_inr": _r(monthly_cost),
            "staff_hours_saved": round(hours_saved),
            "labour_saving_inr": _r(labour_saving * n),
            "supplier_recovery_uplift_inr": _r(recovery_uplift * n),
            "net_benefit_labour_only_inr": _r(labour_saving * n - monthly_cost),
            "net_benefit_with_recovery_upside_inr": _r(monthly_benefit - monthly_cost),
        },
    }
