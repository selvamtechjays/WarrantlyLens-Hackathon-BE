"""Supplier Recovery Workflow.

A recovery is only ever *initiated* by the system; it is never sent to a supplier until a manager
approves it (human-in-the-loop guarantee).
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.rules import RecoveryAssessment
from app.models import ApprovalRequest, SupplierContract, SupplierRecovery, WarrantyClaim
from app.models.enums import ApprovalStatus, ApprovalType, ClaimStatus, RecoveryStatus
from app.services.sequences import RECOVERY_SEQUENCE, next_document_number


class SupplierRecoveryWorkflow:
    @staticmethod
    async def initiate(
        db: AsyncSession,
        *,
        claim: WarrantyClaim,
        contract: SupplierContract | None,
        assessment: RecoveryAssessment,
        supplier_name: str,
    ) -> tuple[SupplierRecovery, ApprovalRequest] | None:
        """Create a recovery pending manager approval. Caller owns the transaction."""
        if claim.status != ClaimStatus.FILED.value:
            raise ValueError("Supplier recovery can only be initiated for a filed claim")
        if not assessment.eligible or contract is None or assessment.submit_by is None:
            return None

        recovery = SupplierRecovery(
            recovery_number=await next_document_number(db, RECOVERY_SEQUENCE),
            claim_id=claim.id,
            supplier_id=claim.supplier_id,
            contract_id=contract.id,
            part_amount=assessment.part_amount,
            labour_amount=assessment.labour_amount,
            recoverable_amount=assessment.recoverable_amount,
            status=RecoveryStatus.PENDING_APPROVAL.value,
            submit_by=assessment.submit_by,
        )
        db.add(recovery)
        await db.flush()

        approval = ApprovalRequest(
            request_type=ApprovalType.SUPPLIER_RECOVERY_APPROVAL.value,
            status=ApprovalStatus.PENDING.value,
            claim_id=claim.id,
            recovery_id=recovery.id,
            reasons=["SUPPLIER_RECOVERY_REQUIRES_APPROVAL"],
            summary=(
                f"Recover {assessment.recoverable_amount} from {supplier_name} for claim "
                f"{claim.claim_number} (batch {claim.batch_code}); submit by {assessment.submit_by.isoformat()}"
            ),
            amount=assessment.recoverable_amount,
            priority=2,
        )
        db.add(approval)
        await db.flush()
        return recovery, approval
