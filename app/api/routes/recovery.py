"""Supplier recovery agent: run it on a claim, see the queue and decisions, record the human review."""

import uuid
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.deps import require_role
from app.db.session import get_db
from app.models import RecoveryDecision, WarrantyClaim
from app.models.enums import ClaimStatus
from app.recovery.agent import RecoveryAgent, decision_out, review_decision
from app.recovery.schema import STAGE_ORDER

router = APIRouter(tags=["recovery"], prefix="/recovery")


class RunIn(BaseModel):
    claim_id: str
    planner: Literal["gemini", "rules"] | None = None


class ReviewIn(BaseModel):
    action: Literal["CONFIRM", "OVERRIDE"]
    reviewer: str = "Warranty manager"
    note: str | None = None


@router.post("/run", dependencies=[Depends(require_role("manufacturer"))], summary="Run the recovery agent on one claim")
async def run(body: RunIn) -> dict:
    return await RecoveryAgent(planner_kind=body.planner).run(body.claim_id)


@router.get("/queue", summary="Reimbursed claims with their latest recovery decision")
async def queue(db: AsyncSession = Depends(get_db)) -> dict:
    claims = (await db.execute(
        select(WarrantyClaim)
        # Supplier recovery starts once the manufacturer has reimbursed the dealer.
        .where(WarrantyClaim.status == ClaimStatus.FILED.value, WarrantyClaim.stage == "REIMBURSED",
               WarrantyClaim.claim_number != "W-0950")
        .options(selectinload(WarrantyClaim.vehicle), selectinload(WarrantyClaim.part), selectinload(WarrantyClaim.recovery))
        .order_by(WarrantyClaim.claim_number)
    )).scalars().all()
    rows = (await db.execute(select(RecoveryDecision).order_by(RecoveryDecision.created_at))).scalars().all()
    latest: dict[str, RecoveryDecision] = {}
    for r in rows:
        latest[r.claim_ref] = r
    items = []
    for c in claims:
        d = latest.get(c.claim_number)
        items.append({
            "claim_id": c.claim_number,
            "source": c.source,
            "vehicle_id": c.vehicle.registration_number,
            "vehicle_model": c.vehicle.model,
            "part_number": c.part.part_number if c.part else c.reported_part_number,
            "note": c.failure_description,
            "failure_date": c.repair_date.isoformat(),
            "claim_amount": float(c.claim_amount),
            "decision": decision_out(d) if d else None,
        })
    # Requested IDs that do not exist still have their decision listed (e.g. CLAIM_NOT_FOUND).
    known = {c.claim_number for c in claims}
    orphans = [decision_out(r) for ref, r in latest.items() if ref not in known and r.claim_id is None]
    return {"stages": STAGE_ORDER, "claims": items, "unmatched_decisions": orphans}


@router.get("/decisions", summary="Recovery decisions, newest first")
async def decisions(limit: int = Query(100, ge=1, le=500), db: AsyncSession = Depends(get_db)) -> list[dict]:
    rows = (await db.execute(select(RecoveryDecision).order_by(RecoveryDecision.created_at.desc()).limit(limit))).scalars().all()
    return [decision_out(r) for r in rows]


@router.get("/decisions/{decision_id}")
async def decision(decision_id: uuid.UUID, db: AsyncSession = Depends(get_db)) -> dict:
    row = await db.get(RecoveryDecision, decision_id)
    if row is None:
        raise HTTPException(404, "Decision not found")
    return decision_out(row)


@router.post("/decisions/{decision_id}/review", dependencies=[Depends(require_role("manufacturer"))],
             summary="Human review: CONFIRM (on RECOVER this sends the claim to the supplier) or OVERRIDE")
async def review(decision_id: uuid.UUID, body: ReviewIn) -> dict:
    try:
        return await review_decision(decision_id, body.action, body.reviewer, body.note)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
