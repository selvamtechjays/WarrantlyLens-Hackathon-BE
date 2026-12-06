"""Claim Voiding Workflow: undo a filed claim (transaction safety).

A mechanic can withdraw their own claim by voice within the void window; a manager can void any claim. Voiding
cancels the linked supplier recovery and any pending approvals, unless the recovery has already been sent to the
supplier, in which case the claim must be handled by a manager outside this flow. Every void is audited.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import get_settings
from app.db.base import utcnow
from app.models import ApprovalRequest, WarrantyClaim
from app.models.enums import ApprovalStatus, ClaimStatus, EventActor, EventType, RecoveryStatus
from app.services.audit_trail import record_event

VOIDABLE = {ClaimStatus.FILED.value, ClaimStatus.PENDING_REVIEW.value}


class VoidError(Exception):
    def __init__(self, message: str, status_code: int = 409) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass
class VoidOutcome:
    claim_number: str
    recovery_cancelled: str | None
    approvals_cancelled: int

    def to_dict(self) -> dict:
        return {"claim_number": self.claim_number, "status": ClaimStatus.VOIDED.value,
                "recovery_cancelled": self.recovery_cancelled, "approvals_cancelled": self.approvals_cancelled}


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


async def void_claim(
    db: AsyncSession,
    claim_number: str,
    *,
    reason: str,
    actor: EventActor,
    mechanic_id: uuid.UUID | None = None,
    voice_session_id: uuid.UUID | None = None,
) -> VoidOutcome:
    claim = (
        await db.execute(
            select(WarrantyClaim).options(selectinload(WarrantyClaim.recovery))
            .where(WarrantyClaim.claim_number == claim_number).with_for_update()
        )
    ).scalar_one_or_none()
    if claim is None:
        raise VoidError(f"Claim {claim_number} not found", 404)
    if claim.status not in VOIDABLE:
        raise VoidError(f"Claim {claim_number} is {claim.status} and cannot be voided")

    if actor == EventActor.MECHANIC:
        if mechanic_id is None or claim.mechanic_id != mechanic_id:
            raise VoidError("A mechanic can only void their own claims", 403)
        window = timedelta(minutes=get_settings().claim_void_window_minutes)
        filed_at = _aware(claim.filed_at or claim.created_at)
        if utcnow() - filed_at > window:
            raise VoidError(
                f"Claim {claim_number} was filed more than {window.seconds // 60} minutes ago; ask a manager to void it"
            )

    recovery = claim.recovery
    if recovery is not None and recovery.status == RecoveryStatus.SUBMITTED_TO_SUPPLIER.value:
        raise VoidError(f"Recovery {recovery.recovery_number} was already sent to the supplier; a manager must handle this claim")

    claim.status = ClaimStatus.VOIDED.value
    claim.stage = "VOIDED"
    claim.decided_at = utcnow()
    recovery_cancelled = None
    if recovery is not None and recovery.status == RecoveryStatus.PENDING_APPROVAL.value:
        recovery.status = RecoveryStatus.CANCELLED.value
        recovery.decided_at = utcnow()
        recovery_cancelled = recovery.recovery_number
    # Recovery-agent decisions still waiting for review are closed with the claim.
    from app.models import RecoveryDecision

    for row in (await db.execute(select(RecoveryDecision).where(
            RecoveryDecision.claim_id == claim.id, RecoveryDecision.review_status == "PENDING"))).scalars().all():
        row.review_status = "VOIDED"

    approvals = (
        await db.execute(
            select(ApprovalRequest).where(ApprovalRequest.claim_id == claim.id, ApprovalRequest.status == ApprovalStatus.PENDING.value)
        )
    ).scalars().all()
    for approval in approvals:
        approval.status = ApprovalStatus.CANCELLED.value
        approval.decided_at = utcnow()
        approval.decision_notes = f"Claim voided: {reason}"
    await db.commit()

    await record_event(
        EventType.CLAIM_VOIDED,
        actor,
        f"Claim {claim_number} voided ({reason})" + (f"; recovery {recovery_cancelled} cancelled" if recovery_cancelled else ""),
        claim_id=claim.id,
        voice_session_id=voice_session_id,
        payload={"reason": reason, "recovery_cancelled": recovery_cancelled, "approvals_cancelled": len(approvals)},
    )
    return VoidOutcome(claim_number, recovery_cancelled, len(approvals))
