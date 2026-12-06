"""Manager Approval Workflow: human decisions on exception claims and supplier recoveries."""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.event_bus import event_bus, mechanic_topic
from app.db.base import utcnow
from app.models import ApprovalRequest, RecoveryDecision, SupplierRecovery, VehicleComponent, WarrantyClaim
from app.models.enums import (
    ApprovalDecision,
    ApprovalStatus,
    ApprovalType,
    ClaimStage,
    ClaimStatus,
    EventActor,
    EventType,
    RecoveryStatus,
)
from app.services.audit_trail import record_event
from app.services.sequences import RECOVERY_REFERENCE_SEQUENCE, next_document_number


class ApprovalError(Exception):
    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass
class DecisionOutcome:
    approval: ApprovalRequest
    claim: WarrantyClaim
    follow_up_recovery: SupplierRecovery | None = None


async def _load_approval(db: AsyncSession, approval_id: uuid.UUID) -> ApprovalRequest:
    stmt = (
        select(ApprovalRequest)
        .options(
            selectinload(ApprovalRequest.claim).selectinload(WarrantyClaim.component).selectinload(VehicleComponent.supplier),
            selectinload(ApprovalRequest.claim).selectinload(WarrantyClaim.part),
            selectinload(ApprovalRequest.recovery),
        )
        .where(ApprovalRequest.id == approval_id)
        .with_for_update()
    )
    approval = (await db.execute(stmt)).scalar_one_or_none()
    if approval is None:
        raise ApprovalError("Approval request not found", 404)
    if approval.status != ApprovalStatus.PENDING.value:
        raise ApprovalError(f"Approval request is already {approval.status}", 409)
    return approval


class ManagerApprovalWorkflow:
    @staticmethod
    async def decide(
        db: AsyncSession,
        approval_id: uuid.UUID,
        decision: ApprovalDecision,
        manager_name: str,
        notes: str | None = None,
    ) -> DecisionOutcome:
        approval = await _load_approval(db, approval_id)
        claim = approval.claim
        now = utcnow()
        approval.status = (
            ApprovalStatus.APPROVED.value if decision == ApprovalDecision.APPROVE else ApprovalStatus.REJECTED.value
        )
        approval.decided_by = manager_name
        approval.decision_notes = notes
        approval.decided_at = now

        follow_up: SupplierRecovery | None = None
        if approval.request_type == ApprovalType.CLAIM_EXCEPTION_REVIEW.value:
            claim.decided_at = now
            if decision == ApprovalDecision.APPROVE:
                claim.status = ClaimStatus.FILED.value
                claim.filed_at = now
                claim.stage = ClaimStage.WITH_MANUFACTURER.value  # dealer approved: on to the manufacturer
            else:
                claim.status = ClaimStatus.REJECTED.value
                claim.stage = ClaimStage.REJECTED.value
            claim.dealer_decided_by, claim.dealer_decided_at, claim.dealer_note = manager_name, now, notes

        elif approval.request_type == ApprovalType.SUPPLIER_RECOVERY_APPROVAL.value:
            recovery = approval.recovery
            if recovery is None:
                raise ApprovalError("Approval request has no recovery attached", 500)
            recovery.decided_at = now
            if decision == ApprovalDecision.APPROVE:
                recovery.status = RecoveryStatus.SUBMITTED_TO_SUPPLIER.value
                recovery.supplier_reference = await next_document_number(db, RECOVERY_REFERENCE_SEQUENCE)
            else:
                recovery.status = RecoveryStatus.REJECTED.value
            # Keep the recovery agent's decision in step when the approval is made from the approvals queue.
            pending = (await db.execute(
                select(RecoveryDecision).where(RecoveryDecision.recovery_id == recovery.id,
                                               RecoveryDecision.review_status == "PENDING")
            )).scalars().all()
            for row in pending:
                row.review_status = "CONFIRMED" if decision == ApprovalDecision.APPROVE else "OVERRIDDEN"
                row.reviewed_by, row.review_note, row.reviewed_at = manager_name, notes, now

        await db.commit()
        outcome = DecisionOutcome(approval, claim, follow_up)
        await _publish_decision(outcome, decision, manager_name, notes)
        return outcome


async def _publish_decision(
    outcome: DecisionOutcome, decision: ApprovalDecision, manager_name: str, notes: str | None
) -> None:
    approval, claim = outcome.approval, outcome.claim
    verb = "approved" if decision == ApprovalDecision.APPROVE else "rejected"
    await record_event(
        EventType.MANAGER_DECISION,
        EventActor.MANAGER,
        f"{manager_name} {verb} {approval.request_type.replace('_', ' ').lower()} for {claim.claim_number}",
        claim_id=claim.id,
        payload={"approval_id": str(approval.id), "decision": decision.value, "notes": notes},
    )
    if approval.request_type == ApprovalType.SUPPLIER_RECOVERY_APPROVAL.value and decision == ApprovalDecision.APPROVE:
        recovery = approval.recovery
        await record_event(
            EventType.RECOVERY_SUBMITTED,
            EventActor.SYSTEM,
            f"Recovery {recovery.recovery_number} of {recovery.recoverable_amount} submitted to supplier",
            claim_id=claim.id,
            payload={"supplier_reference": recovery.supplier_reference},
        )
    if outcome.follow_up_recovery:
        rec = outcome.follow_up_recovery
        await record_event(
            EventType.RECOVERY_INITIATED,
            EventActor.SYSTEM,
            f"Recovery {rec.recovery_number} of {rec.recoverable_amount} pending manager approval",
            claim_id=claim.id,
        )
    if approval.request_type == ApprovalType.CLAIM_EXCEPTION_REVIEW.value:
        message = f"Claim {claim.claim_number} was {verb} by {manager_name}."
        event_bus.publish(
            mechanic_topic(claim.mechanic_id),
            {"type": "notification", "claim_number": claim.claim_number, "status": claim.status, "message": message},
        )
        await record_event(
            EventType.MECHANIC_NOTIFIED,
            EventActor.SYSTEM,
            message,
            claim_id=claim.id,
            payload={"mechanic_id": str(claim.mechanic_id)},
        )
