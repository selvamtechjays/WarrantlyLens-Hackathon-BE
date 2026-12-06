"""Manager approval queue."""

import uuid

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.deps import require_role
from app.api.serializers import approval_out
from app.db.session import get_db
from app.models import ApprovalRequest
from app.models.enums import ApprovalStatus, ApprovalType
from app.schemas import ApprovalDecisionIn, ApprovalDecisionOut, ApprovalRequestOut
from app.services.manager_approval import ApprovalError, ManagerApprovalWorkflow

router = APIRouter(prefix="/approvals", tags=["approvals"], dependencies=[Depends(require_role("showroom", "manufacturer"))])

APPROVAL_LOAD = (selectinload(ApprovalRequest.claim), selectinload(ApprovalRequest.recovery))


@router.get("", response_model=list[ApprovalRequestOut])
async def list_approvals(
    status: ApprovalStatus | None = ApprovalStatus.PENDING,
    request_type: ApprovalType | None = None,
    db: AsyncSession = Depends(get_db),
) -> list[ApprovalRequestOut]:
    stmt = select(ApprovalRequest).options(*APPROVAL_LOAD).order_by(ApprovalRequest.priority, ApprovalRequest.created_at)
    if status:
        stmt = stmt.where(ApprovalRequest.status == status.value)
    if request_type:
        stmt = stmt.where(ApprovalRequest.request_type == request_type.value)
    return [approval_out(a) for a in (await db.execute(stmt)).scalars().all()]


@router.post("/{approval_id}/decision", response_model=ApprovalDecisionOut)
async def decide(approval_id: uuid.UUID, body: ApprovalDecisionIn, db: AsyncSession = Depends(get_db)) -> ApprovalDecisionOut:
    try:
        outcome = await ManagerApprovalWorkflow.decide(db, approval_id, body.decision, body.manager_name, body.notes)
    except ApprovalError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc
    stmt = select(ApprovalRequest).options(*APPROVAL_LOAD).where(ApprovalRequest.id == approval_id)
    approval = (await db.execute(stmt.execution_options(populate_existing=True))).scalar_one()
    return ApprovalDecisionOut(
        approval=approval_out(approval),
        claim_status=outcome.claim.status,
        follow_up_recovery_number=outcome.follow_up_recovery.recovery_number if outcome.follow_up_recovery else None,
    )
