"""Warranty claims and supplier recoveries (read APIs, plus manager void)."""

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.deps import current_user, require_role
from app.api.serializers import claim_out, recovery_out
from app.core.auth import Principal
from app.db.session import get_db
from app.models import Dealership, JobCard, Mechanic, SupplierRecovery, WarrantyClaim
from app.models.enums import ClaimStage, ClaimStatus, EventActor, JobCardStatus, RecoveryStatus
from app.services.claim_chain import ChainError, dealer_action, manufacturer_action, mechanic_answer
from app.services.claim_voiding import VoidError, void_claim
from app.schemas import ChainActionIn, SupplierRecoveryOut, WarrantyClaimDetailOut, WarrantyClaimOut

router = APIRouter(tags=["claims"])

CLAIM_LOAD = (
    selectinload(WarrantyClaim.vehicle),
    selectinload(WarrantyClaim.part),
    selectinload(WarrantyClaim.supplier),
    selectinload(WarrantyClaim.mechanic),
    selectinload(WarrantyClaim.recovery).selectinload(SupplierRecovery.supplier),
    selectinload(WarrantyClaim.job_card),
    selectinload(WarrantyClaim.dealership),
)


def is_oem(user: Principal) -> bool:
    return "manufacturer" in user.roles


async def scope_claims(stmt, user: Principal, db: AsyncSession):
    """Showroom users see their dealership's claims; a mechanic sees the claims they reported."""
    if is_oem(user):
        return stmt
    if user.dealership:
        dealer_id = (await db.execute(select(Dealership.id).where(Dealership.code == user.dealership))).scalar_one_or_none()
        stmt = stmt.where(WarrantyClaim.dealership_id == dealer_id)
    if user.roles == ["mechanic"] and user.mechanic_code:
        stmt = stmt.join(Mechanic, WarrantyClaim.mechanic_id == Mechanic.id).where(Mechanic.employee_code == user.mechanic_code)
    return stmt


@router.get("/claims", response_model=list[WarrantyClaimOut])
async def list_claims(
    status: ClaimStatus | None = None,
    stage: ClaimStage | None = None,
    source: str | None = None,
    registration_number: str | None = None,
    verdict: str | None = None,
    limit: int = Query(50, ge=1, le=500),
    db: AsyncSession = Depends(get_db),
    user: Principal = Depends(current_user),
) -> list[WarrantyClaimOut]:
    stmt = select(WarrantyClaim).options(*CLAIM_LOAD).order_by(WarrantyClaim.created_at.desc()).limit(limit)
    if status:
        stmt = stmt.where(WarrantyClaim.status == status.value)
    if stage:
        stmt = stmt.where(WarrantyClaim.stage == stage.value)
    if source:
        stmt = stmt.where(WarrantyClaim.source == source.upper())
    if verdict:
        stmt = stmt.where(WarrantyClaim.verdict == verdict.upper())
    stmt = await scope_claims(stmt, user, db)
    claims = list((await db.execute(stmt)).scalars().all())
    if registration_number:
        key = registration_number.replace(" ", "").upper()
        claims = [c for c in claims if c.vehicle.registration_number == key]
    return [claim_out(c, supplier_view=is_oem(user), mechanic_view=user.role == "mechanic") for c in claims]


@router.get("/claims/{claim_number}", response_model=WarrantyClaimDetailOut)
async def get_claim(claim_number: str, db: AsyncSession = Depends(get_db),
                    user: Principal = Depends(current_user)) -> WarrantyClaimDetailOut:
    stmt = select(WarrantyClaim).options(*CLAIM_LOAD).where(WarrantyClaim.claim_number == claim_number.upper())
    claim = (await db.execute(await scope_claims(stmt, user, db))).scalar_one_or_none()
    if claim is None:
        raise HTTPException(404, "Claim not found")
    out = claim_out(claim, detail=True, supplier_view=is_oem(user), mechanic_view=user.role == "mechanic")
    if user.role != "mechanic":  # the claim against the manufacturer's warranty contract, check by check
        from app.services.warranty_checks import claim_checks

        found = await claim_checks(db, claim)
        out.checks, out.warranty_contract = found["checks"], found["warranty_contract"]
    return out  # type: ignore[return-value]


@router.get("/recoveries", response_model=list[SupplierRecoveryOut])
async def list_recoveries(status: RecoveryStatus | None = None, db: AsyncSession = Depends(get_db)) -> list[SupplierRecoveryOut]:
    stmt = (
        select(SupplierRecovery)
        .options(selectinload(SupplierRecovery.supplier), selectinload(SupplierRecovery.claim))
        .order_by(SupplierRecovery.created_at.desc())
    )
    if status:
        stmt = stmt.where(SupplierRecovery.status == status.value)
    return [recovery_out(r, r.claim.claim_number) for r in (await db.execute(stmt)).scalars().all()]


async def _reload(db: AsyncSession, claim_number: str, user: Principal) -> WarrantyClaimOut:
    stmt = select(WarrantyClaim).options(*CLAIM_LOAD).where(WarrantyClaim.claim_number == claim_number.upper())
    claim = (await db.execute(stmt.execution_options(populate_existing=True))).scalar_one()
    return claim_out(claim, detail=True, supplier_view=is_oem(user), mechanic_view=user.role == "mechanic")


async def _own_claim(db: AsyncSession, claim_number: str, user: Principal) -> None:
    stmt = select(WarrantyClaim.id).where(WarrantyClaim.claim_number == claim_number.upper())
    if (await db.execute(await scope_claims(stmt, user, db))).first() is None:
        raise HTTPException(404, "Claim not found")


@router.post("/claims/{claim_number}/dealer-action", response_model=WarrantyClaimDetailOut,
             summary="Showroom: SUBMIT to the manufacturer, CUSTOMER_PAY, ASK_MECHANIC, or ANSWER the manufacturer")
async def dealer_action_route(claim_number: str, body: ChainActionIn, db: AsyncSession = Depends(get_db),
                              user: Principal = Depends(require_role("showroom"))) -> WarrantyClaimOut:
    await _own_claim(db, claim_number, user)
    try:
        await dealer_action(db, claim_number, body.action, user.name, body.note)
    except ChainError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc
    return await _reload(db, claim_number, user)


@router.post("/claims/{claim_number}/mechanic-answer", response_model=WarrantyClaimDetailOut,
             summary="Mechanic: answer the showroom's question on a claim")
async def mechanic_answer_route(claim_number: str, body: ChainActionIn, db: AsyncSession = Depends(get_db),
                                user: Principal = Depends(require_role("mechanic"))) -> WarrantyClaimOut:
    await _own_claim(db, claim_number, user)
    try:
        await mechanic_answer(db, claim_number, user.name, body.note)
    except ChainError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc
    return await _reload(db, claim_number, user)


@router.post("/claims/{claim_number}/manufacturer-action", response_model=WarrantyClaimDetailOut,
             summary="Manufacturer: APPROVE (reimburse, supplier recovery starts), REJECT, or ASK_DEALER for more information")
async def manufacturer_action_route(claim_number: str, body: ChainActionIn, db: AsyncSession = Depends(get_db),
                                    user: Principal = Depends(require_role("manufacturer"))) -> WarrantyClaimOut:
    planner = body.recovery_planner if body.recovery_planner in ("gemini", "rules") else None
    try:
        await manufacturer_action(db, claim_number, body.action, user.name, body.note, planner)
    except ChainError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc
    return await _reload(db, claim_number, user)


@router.get("/job-cards", summary="Job cards opened at the showroom (OPEN ones wait for the mechanic)")
async def list_job_cards(status: JobCardStatus | None = None, limit: int = Query(50, ge=1, le=200),
                         db: AsyncSession = Depends(get_db), user: Principal = Depends(current_user)) -> list[dict]:
    stmt = select(JobCard).options(selectinload(JobCard.vehicle)).order_by(JobCard.created_at.desc()).limit(limit)
    if status:
        stmt = stmt.where(JobCard.status == status.value)
    if user.dealership and not is_oem(user):
        stmt = stmt.join(Dealership, JobCard.dealership_id == Dealership.id).where(Dealership.code == user.dealership)
    jobs = (await db.execute(stmt)).scalars().all()
    claims = {}
    if jobs:
        rows = (await db.execute(select(WarrantyClaim.job_card_id, WarrantyClaim.claim_number, WarrantyClaim.stage, WarrantyClaim.verdict)
                                 .where(WarrantyClaim.job_card_id.in_([j.id for j in jobs])))).all()
        claims = {r[0]: {"claim_number": r[1], "stage": r[2], "verdict": r[3]} for r in rows}
    return [{
        "job_number": j.job_number, "status": j.status, "complaint": j.complaint, "odometer_km": j.odometer_km,
        "opened_by": j.opened_by, "created_at": j.created_at, "registration_number": j.vehicle.registration_number or j.vehicle.vin,
        "model": j.vehicle.model, "variant": j.vehicle.variant, "customer_name": j.vehicle.customer_name,
        "sale_date": j.vehicle.sale_date, "claim": claims.get(j.id),
    } for j in jobs]


@router.post("/claims/{claim_number}/void", dependencies=[Depends(require_role("showroom", "manufacturer"))],
             summary="Manager undo: void a filed claim and cancel its pending recovery and approvals")
async def void_claim_endpoint(
    claim_number: str, reason: str = Body(..., embed=True), db: AsyncSession = Depends(get_db)
) -> dict:
    try:
        outcome = await void_claim(db, claim_number.upper(), reason=reason, actor=EventActor.MANAGER)
    except VoidError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc
    return outcome.to_dict()
