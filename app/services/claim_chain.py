"""Showroom -> manufacturer chain for a warranty claim (the supplier stage is the recovery agent).

1. The mechanic reports the failure on the claim ticket; the agent analyses it against the manufacturer's
   warranty terms: WARRANTY (free), CUSTOMER_PAY, or NEED_INFO.                       stage AWAITING_DEALER
2. The showroom acts on it:
     SUBMIT        -> the manufacturer reimburses it                                  stage WITH_MANUFACTURER
     CUSTOMER_PAY  -> not covered; paid repair, never submitted                       stage CUSTOMER_PAY
     ASK_MECHANIC  -> the mechanic answers, then it comes back                        stage INFO_FROM_MECHANIC
3. The manufacturer verifies it:
     APPROVE       -> reimburses the dealer, supplier recovery starts                  stage REIMBURSED
     REJECT                                                                            stage REJECTED
     ASK_DEALER    -> the showroom answers (asking the mechanic if it must), then it comes back
                      (also from REIMBURSED, when the recovery check needs more information)  stage INFO_FROM_DEALER

Every question and answer is kept on the claim's info_thread, so each side sees the whole conversation.
"""

from __future__ import annotations

from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.core.event_bus import event_bus, mechanic_topic
from app.db.base import utcnow
from app.models import ApprovalRequest, JobCard, WarrantyClaim
from app.models.enums import (
    ApprovalStatus,
    ApprovalType,
    ClaimStage,
    ClaimStatus,
    EventActor,
    EventType,
    JobCardStatus,
    Verdict,
)
from app.services.audit_trail import record_event

DEALER_ACTIONS = ("SUBMIT", "CUSTOMER_PAY", "ASK_MECHANIC", "ANSWER")
MANUFACTURER_ACTIONS = ("APPROVE", "REJECT", "ASK_DEALER")
S = ClaimStage


class ChainError(Exception):
    def __init__(self, message: str, status_code: int = 409) -> None:
        super().__init__(message)
        self.status_code = status_code


async def _load(db: AsyncSession, claim_number: str) -> WarrantyClaim:
    claim = (await db.execute(
        select(WarrantyClaim).where(WarrantyClaim.claim_number == claim_number.upper()).with_for_update()
    )).scalar_one_or_none()
    if claim is None:
        raise ChainError(f"Claim {claim_number} not found", 404)
    return claim


def _need(note: str | None, what: str) -> str:
    text = (note or "").strip()
    if not text:
        raise ChainError(f"Write {what}", 422)
    return text


def _post(claim: WarrantyClaim, sender: str, to: str, by: str, text: str, kind: str) -> None:
    claim.info_thread = [*(claim.info_thread or []),
                         {"from": sender, "to": to, "by": by, "text": text, "kind": kind, "at": utcnow().isoformat()}]
    flag_modified(claim, "info_thread")


def _stage(claim: WarrantyClaim, *allowed: ClaimStage) -> None:
    if claim.stage not in {s.value for s in allowed}:
        raise ChainError(f"Claim {claim.claim_number} is at stage {claim.stage}; this needs {' or '.join(s.value for s in allowed)}")


async def _resolve_exception_reviews(db: AsyncSession, claim: WarrantyClaim, approve: bool, by: str, note: str | None) -> None:
    for approval in (await db.execute(select(ApprovalRequest).where(
            ApprovalRequest.claim_id == claim.id, ApprovalRequest.status == ApprovalStatus.PENDING.value,
            ApprovalRequest.request_type == ApprovalType.CLAIM_EXCEPTION_REVIEW.value))).scalars().all():
        approval.status = ApprovalStatus.APPROVED.value if approve else ApprovalStatus.REJECTED.value
        approval.decided_by, approval.decision_notes, approval.decided_at = by, note, utcnow()


async def _close_job(db: AsyncSession, claim: WarrantyClaim) -> None:
    if claim.job_card_id:
        job = await db.get(JobCard, claim.job_card_id)
        if job:
            job.status = JobCardStatus.CLOSED.value


def _notify_mechanic(claim: WarrantyClaim, message: str) -> None:
    if claim.mechanic_id:
        event_bus.publish(mechanic_topic(claim.mechanic_id), {
            "type": "notification", "claim_number": claim.claim_number, "status": claim.status,
            "stage": claim.stage, "message": message,
        })


async def dealer_action(db: AsyncSession, claim_number: str, action: str, by: str, note: str | None = None) -> WarrantyClaim:
    """Showroom: submit for reimbursement, mark customer-pay, ask the mechanic, or answer the manufacturer."""
    action = action.upper()
    if action not in DEALER_ACTIONS:
        raise ChainError(f"Unknown showroom action {action}", 422)
    claim = await _load(db, claim_number)
    now = utcnow()

    if action == "SUBMIT":
        _stage(claim, S.AWAITING_DEALER)
        if claim.status not in (ClaimStatus.FILED.value, ClaimStatus.PENDING_REVIEW.value):
            raise ChainError(f"Claim {claim.claim_number} is {claim.status}")
        if claim.verdict == Verdict.CUSTOMER_PAY.value:
            raise ChainError("Not covered by the warranty terms, so it cannot be submitted; mark it customer-pay", 422)
        if claim.verdict == Verdict.NEED_INFO.value or claim.exception_reasons:
            _need(note, "a note saying why this claim is still eligible to submit")
        await _resolve_exception_reviews(db, claim, True, by, note)
        claim.status = ClaimStatus.FILED.value
        claim.filed_at = claim.filed_at or now
        claim.stage = S.WITH_MANUFACTURER.value
        message = f"Claim {claim.claim_number} was submitted to the manufacturer for reimbursement by {by}."
    elif action == "CUSTOMER_PAY":
        _stage(claim, S.AWAITING_DEALER)
        await _resolve_exception_reviews(db, claim, False, by, note)
        claim.status = ClaimStatus.REJECTED.value
        claim.stage = S.CUSTOMER_PAY.value
        await _close_job(db, claim)
        message = f"Claim {claim.claim_number} is not covered; {by} closed it as a paid repair."
    elif action == "ASK_MECHANIC":
        _stage(claim, S.AWAITING_DEALER, S.INFO_FROM_DEALER)
        text = _need(note, "the question for the mechanic")
        claim.mechanic_return_stage = claim.stage
        claim.stage = S.INFO_FROM_MECHANIC.value
        _post(claim, "showroom", "mechanic", by, text, "question")
        message = f"{by} asked the mechanic about {claim.claim_number}: {text}"
    else:  # ANSWER the manufacturer's question
        _stage(claim, S.INFO_FROM_DEALER)
        text = _need(note, "the answer for the manufacturer")
        claim.stage = claim.dealer_return_stage or S.WITH_MANUFACTURER.value
        claim.dealer_return_stage = None
        _post(claim, "showroom", "manufacturer", by, text, "answer")
        message = f"{by} answered the manufacturer on {claim.claim_number}."

    if action in ("SUBMIT", "CUSTOMER_PAY"):
        claim.dealer_decided_by, claim.dealer_decided_at, claim.dealer_note = by, now, note
        claim.decided_at = now
    await db.commit()

    event = {"SUBMIT": EventType.DEALER_DECISION, "CUSTOMER_PAY": EventType.DEALER_DECISION,
             "ASK_MECHANIC": EventType.INFO_REQUESTED, "ANSWER": EventType.INFO_PROVIDED}[action]
    await record_event(event, EventActor.SHOWROOM, message, claim_id=claim.id,
                       payload={"action": action, "note": note, "stage": claim.stage})
    _notify_mechanic(claim, message)
    return claim


async def mechanic_answer(db: AsyncSession, claim_number: str, by: str, note: str | None) -> WarrantyClaim:
    """Mechanic: answer the showroom's question; the claim goes back to where the question came from."""
    claim = await _load(db, claim_number)
    _stage(claim, S.INFO_FROM_MECHANIC)
    text = _need(note, "the answer for the showroom")
    claim.stage = claim.mechanic_return_stage or S.AWAITING_DEALER.value
    claim.mechanic_return_stage = None
    _post(claim, "mechanic", "showroom", by, text, "answer")
    await db.commit()
    await record_event(EventType.INFO_PROVIDED, EventActor.MECHANIC, f"{by} answered the showroom on {claim.claim_number}.",
                       claim_id=claim.id, payload={"note": text, "stage": claim.stage})
    return claim


async def manufacturer_action(db: AsyncSession, claim_number: str, action: str, by: str, note: str | None = None,
                              recovery_planner: str | None = None) -> WarrantyClaim:
    """Manufacturer: reimburse (supplier recovery starts), reject, or ask the showroom for more information."""
    action = action.upper()
    if action not in MANUFACTURER_ACTIONS:
        raise ChainError(f"Unknown manufacturer action {action}", 422)
    claim = await _load(db, claim_number)
    now = utcnow()

    if action == "APPROVE":
        _stage(claim, S.WITH_MANUFACTURER)
        claim.stage = S.REIMBURSED.value
        claim.reimbursed_amount = Decimal(claim.claim_amount)
        claim.reimbursed_at = now
        claim.oem_decided_by, claim.oem_decided_at, claim.oem_note = by, now, note
        message = f"Manufacturer verified {claim.claim_number} and reimbursed the dealer Rs {claim.reimbursed_amount:,.0f}."
        event = EventType.MANUFACTURER_DECISION
    elif action == "REJECT":
        _stage(claim, S.WITH_MANUFACTURER)
        text = _need(note, "the reason for rejecting")
        claim.status = ClaimStatus.REJECTED.value
        claim.stage = S.REJECTED.value
        claim.oem_decided_by, claim.oem_decided_at, claim.oem_note = by, now, text
        message = f"Manufacturer rejected {claim.claim_number}: {text}"
        event = EventType.MANUFACTURER_DECISION
    else:  # ASK_DEALER: before paying, or after paying when the supplier recovery needs more evidence
        _stage(claim, S.WITH_MANUFACTURER, S.REIMBURSED)
        text = _need(note, "the question for the showroom")
        claim.dealer_return_stage = claim.stage
        claim.stage = S.INFO_FROM_DEALER.value
        _post(claim, "manufacturer", "showroom", by, text, "question")
        message = f"Manufacturer asked the showroom about {claim.claim_number}: {text}"
        event = EventType.INFO_REQUESTED
    if action in ("APPROVE", "REJECT"):
        await _close_job(db, claim)
    await db.commit()

    await record_event(event, EventActor.MANUFACTURER, message, claim_id=claim.id,
                       payload={"action": action, "note": note, "stage": claim.stage})
    _notify_mechanic(claim, message)
    # Supplier recovery is the manufacturer's next step (by voice, or on the Supplier recovery screen): trace the part to
    # its supplier and batch, check the contract, then decide. Nothing runs on its own here.
    return claim
