"""Claim Filing Service: persists an adjudicated claim and routes it (auto-file or manager review)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import date

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.base import utcnow
from app.domain.rules import EXCEPTION_DESCRIPTIONS, warranty_verdict
from app.models import ApprovalRequest, JobCard, SupplierRecovery, Vehicle, WarrantyClaim
from app.models.enums import ApprovalStatus, ApprovalType, ClaimStage, ClaimStatus, ExceptionReason, JobCardStatus
from app.services.claim_adjudication import AdjudicationResult
from app.services.sequences import CLAIM_SEQUENCE, next_document_number

HIGH_PRIORITY_REASONS = {ExceptionReason.HIGH_VALUE, ExceptionReason.ACCIDENT_OR_MISUSE, ExceptionReason.DUPLICATE_CLAIM}


@dataclass
class ClaimDetails:
    mechanic_id: uuid.UUID
    voice_session_id: uuid.UUID | None
    repair_date: date
    odometer_km: int
    failure_description: str
    cause_category: str
    repair_action: str
    spoken_language: str | None
    extraction_confidence: float | None
    job_card_id: uuid.UUID | None = None
    dealership_id: uuid.UUID | None = None
    part_evidence: dict = field(default_factory=dict)


@dataclass
class FilingOutcome:
    claim: WarrantyClaim
    review_request: ApprovalRequest | None
    recovery: SupplierRecovery | None
    recovery_request: ApprovalRequest | None

    def to_dict(self) -> dict:
        claim = self.claim
        return {
            "claim_number": claim.claim_number,
            "status": claim.status,
            "stage": claim.stage,
            "verdict": claim.verdict,
            "verdict_reasons": claim.verdict_reasons,
            "claim_amount": str(claim.claim_amount),
            "exception_reasons": claim.exception_reasons,
            "held_for_manager_review": self.review_request is not None,
            "supplier_recovery": (
                {
                    "recovery_number": self.recovery.recovery_number,
                    "recoverable_amount": str(self.recovery.recoverable_amount),
                    "status": self.recovery.status,
                    "submit_by": self.recovery.submit_by.isoformat(),
                }
                if self.recovery
                else None
            ),
        }


async def file_claim(db: AsyncSession, result: AdjudicationResult, details: ClaimDetails) -> FilingOutcome:
    """Persist the claim and every follow-up record in one transaction, then commit."""
    needs_review = result.requires_manager_review
    verdict, verdict_reasons = warranty_verdict(result.exception_reasons)
    now = utcnow()
    claim = WarrantyClaim(
        claim_number=await next_document_number(db, CLAIM_SEQUENCE),
        voice_session_id=details.voice_session_id,
        mechanic_id=details.mechanic_id,
        vehicle_id=result.vehicle.id,
        component_id=result.component.id,
        part_id=result.part.id,
        supplier_id=result.component.supplier_id,
        batch_code=result.component.batch_code,
        repair_date=details.repair_date,
        odometer_km=details.odometer_km,
        failure_description=details.failure_description,
        cause_category=details.cause_category,
        repair_action=details.repair_action,
        spoken_language=details.spoken_language,
        extraction_confidence=details.extraction_confidence,
        part_cost=result.costs.part_cost,
        labour_cost=result.costs.labour_cost,
        claim_amount=result.costs.total,
        status=ClaimStatus.PENDING_REVIEW.value if needs_review else ClaimStatus.FILED.value,
        exception_reasons=[r.value for r in result.exception_reasons],
        validation_snapshot=result.to_dict(),
        filed_at=None if needs_review else now,
        stage=ClaimStage.AWAITING_DEALER.value,  # every new claim waits for the showroom service manager
        job_card_id=details.job_card_id,
        # A walk-in report (no claim ticket) goes to the showroom that sold the vehicle.
        dealership_id=details.dealership_id or result.vehicle.dealership_id,
        verdict=verdict,
        verdict_reasons=verdict_reasons,
        part_evidence=details.part_evidence,
    )
    db.add(claim)
    await db.flush()

    review_request: ApprovalRequest | None = None
    recovery = recovery_request = None
    if needs_review:
        review_request = ApprovalRequest(
            request_type=ApprovalType.CLAIM_EXCEPTION_REVIEW.value,
            status=ApprovalStatus.PENDING.value,
            claim_id=claim.id,
            reasons=[r.value for r in result.exception_reasons],
            summary=(
                f"{result.part.name} on {result.vehicle.registration_number} at {details.odometer_km:,} km: "
                + "; ".join(EXCEPTION_DESCRIPTIONS[r] for r in result.exception_reasons)
            ),
            amount=result.costs.total,
            priority=1 if HIGH_PRIORITY_REASONS & set(result.exception_reasons) else 2,
        )
        db.add(review_request)
    # Supplier recovery is decided by the recovery agent after filing (see app.recovery), not inline here.

    if details.job_card_id:
        job = await db.get(JobCard, details.job_card_id)
        if job is not None:
            job.status = JobCardStatus.DIAGNOSED.value

    # Keep the vehicle's odometer history current for future plausibility checks.
    vehicle: Vehicle = result.vehicle
    if details.odometer_km > vehicle.last_recorded_odometer_km and not result.odometer_issue:
        vehicle.last_recorded_odometer_km = details.odometer_km

    await db.commit()
    return FilingOutcome(claim, review_request, recovery, recovery_request)
