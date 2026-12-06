"""Showroom records (stock, vehicle history, claim tickets), dealerships, and one dashboard per role."""

from __future__ import annotations

import re
import uuid
from collections import Counter, defaultdict
from datetime import date, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.agent.manufacturer_workflow import dealership_rows, supplier_rows
from app.api.deps import current_user, require_role
from app.core.auth import Principal
from app.db.session import get_db
from app.models import Dealership, JobCard, Mechanic, Vehicle, WarrantyClaim
from app.models.enums import ClaimStage, JobCardStatus
from app.services import batch_traceability, vehicle_registry
from app.services.showroom_records import RecordError, open_job_card, record_sale, registration_taken

router = APIRouter(tags=["operations"])
S = ClaimStage


def _norm(text: str | None) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", text or "").upper()


async def _dealer_id(db: AsyncSession, user: Principal) -> uuid.UUID | None:
    if not user.dealership:
        return None
    return (await db.execute(select(Dealership.id).where(Dealership.code == user.dealership))).scalar_one_or_none()


def _vehicle_row(v: Vehicle) -> dict:
    policy = vehicle_registry.active_policy(v)
    return {
        "vin": v.vin, "registration_number": v.registration_number, "model": v.model, "variant": v.variant, "colour": v.colour,
        "build_date": v.build_date, "sold": v.sale_date is not None, "sale_date": v.sale_date, "customer_name": v.customer_name,
        "customer_phone": v.customer_phone, "odometer_km": v.last_recorded_odometer_km,
        "warranty_plan": policy.plan_name if policy else None,
        "warranty_until": policy.start_date + timedelta(days=round(policy.duration_months * 30.44)) if policy else None,
        "dealership": v.dealership.name if v.dealership else None, "updated_at": v.updated_at,
    }


# ---------------------------------------------------------------- vehicles: stock + purchase history

@router.get("/showroom/vehicles", summary="Stock and vehicle (purchase) history; showroom users see their own dealership")
async def list_vehicles(view: str = Query("all", pattern="^(all|stock|sold)$"), q: str | None = None,
                        limit: int = Query(200, ge=1, le=500), db: AsyncSession = Depends(get_db),
                        user: Principal = Depends(current_user)) -> list[dict]:
    stmt = select(Vehicle).options(selectinload(Vehicle.warranty_policies), selectinload(Vehicle.dealership))
    dealer = await _dealer_id(db, user)
    if dealer:
        stmt = stmt.where(Vehicle.dealership_id == dealer)
    if view == "stock":
        stmt = stmt.where(Vehicle.sale_date.is_(None))
    elif view == "sold":
        stmt = stmt.where(Vehicle.sale_date.is_not(None))
    if q:
        like = f"%{q.strip()}%"
        stmt = stmt.where(or_(Vehicle.customer_name.ilike(like), Vehicle.registration_number.ilike(f"%{_norm(q)}%"),
                              Vehicle.vin.ilike(f"%{_norm(q)}%"), Vehicle.model.ilike(like)))
    # Most recent sales (and edits) first, then stock by model.
    stmt = stmt.order_by(Vehicle.sale_date.is_(None), Vehicle.updated_at.desc(), Vehicle.model).limit(limit)
    return [_vehicle_row(v) for v in (await db.execute(stmt)).scalars().all()]


class SaleIn(BaseModel):
    customer_name: str = Field(min_length=2, max_length=200)
    customer_phone: str | None = Field(default=None, max_length=20)
    registration_number: str | None = Field(default=None, max_length=20)
    sale_date: date | None = None


class VehicleEditIn(BaseModel):
    customer_name: str | None = Field(default=None, min_length=2, max_length=200)
    customer_phone: str | None = Field(default=None, max_length=20)
    registration_number: str | None = Field(default=None, max_length=20)


async def _own_vehicle(db: AsyncSession, vin: str, user: Principal) -> Vehicle:
    v = (await db.execute(select(Vehicle).where(Vehicle.vin == _norm(vin)))).scalar_one_or_none()
    dealer = await _dealer_id(db, user)
    if v is None or (dealer and v.dealership_id != dealer):
        raise HTTPException(404, "Vehicle not found at this showroom")
    return v


@router.post("/showroom/vehicles/{vin}/sale", summary="Book a stock vehicle for a customer (starts the warranty)")
async def sell_vehicle(vin: str, body: SaleIn, db: AsyncSession = Depends(get_db),
                       user: Principal = Depends(require_role("showroom"))) -> dict:
    v = await _own_vehicle(db, vin, user)
    try:
        return await record_sale(db, v.id, customer_name=body.customer_name, customer_phone=_norm(body.customer_phone) or None,
                                 registration_number=_norm(body.registration_number) or None,
                                 sale_date=body.sale_date or date.today(), dealership_id=await _dealer_id(db, user), by=user.name)
    except RecordError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc


@router.patch("/showroom/vehicles/{vin}", summary="Correct a sold vehicle's customer details or add its registration")
async def edit_vehicle(vin: str, body: VehicleEditIn, db: AsyncSession = Depends(get_db),
                       user: Principal = Depends(require_role("showroom"))) -> dict:
    v = await _own_vehicle(db, vin, user)
    if v.sale_date is None:
        raise HTTPException(422, "Book the vehicle first")
    if body.registration_number is not None:
        reg = _norm(body.registration_number) or None
        if reg and await registration_taken(db, reg, except_id=v.id):
            raise HTTPException(409, f"Registration {reg} is already used by another vehicle")
        v.registration_number = reg
    if body.customer_name is not None:
        v.customer_name = body.customer_name.strip()
    if body.customer_phone is not None:
        v.customer_phone = _norm(body.customer_phone) or None
    await db.commit()
    v = (await db.execute(select(Vehicle).options(selectinload(Vehicle.warranty_policies), selectinload(Vehicle.dealership))
                          .where(Vehicle.id == v.id).execution_options(populate_existing=True))).scalar_one()
    return _vehicle_row(v)


# ---------------------------------------------------------------- claim tickets (job cards)

class JobCardIn(BaseModel):
    vehicle_identifier: str = Field(min_length=3, description="Registration, VIN or customer name")
    complaint: str = Field(min_length=3, max_length=1000)
    odometer_km: int | None = Field(default=None, ge=0)
    customer_phone: str | None = None


@router.post("/job-cards", summary="Open a claim ticket (job card) for a sold vehicle")
async def create_job_card(body: JobCardIn, db: AsyncSession = Depends(get_db),
                          user: Principal = Depends(require_role("showroom"))) -> dict:
    match = await vehicle_registry.find_vehicle(db, body.vehicle_identifier)
    vehicle = match.vehicle
    if vehicle is None:
        rows = (await db.execute(select(Vehicle).where(Vehicle.customer_name.ilike(f"%{body.vehicle_identifier.strip()}%")))).scalars().all()
        if len(rows) != 1:
            raise HTTPException(404, "Vehicle not found" if not rows else "More than one vehicle matches; use the registration or VIN")
        vehicle = rows[0]
    try:
        return await open_job_card(db, vehicle.id, complaint=body.complaint, odometer_km=body.odometer_km,
                                   customer_phone=_norm(body.customer_phone) or None, opened_by=user.name,
                                   dealership_id=await _dealer_id(db, user))
    except RecordError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc


# ---------------------------------------------------------------- dealerships (manufacturer)

@router.get("/dealerships", dependencies=[Depends(require_role("manufacturer"))],
            summary="Every dealership: stock, sales, claims waiting, reimbursed, customer-pay")
async def dealerships() -> list[dict]:
    return await dealership_rows()


@router.get("/suppliers/accounts", dependencies=[Depends(require_role("manufacturer"))],
            summary="Every supplier: claims on its parts, recoveries waiting for its payment, paid, disputed")
async def supplier_accounts() -> list[dict]:
    return await supplier_rows()


# ---------------------------------------------------------------- role dashboards

def _amount(v) -> float:
    return float(v or 0)


async def _claims(db: AsyncSession, *where) -> list[WarrantyClaim]:
    stmt = select(WarrantyClaim).options(selectinload(WarrantyClaim.part), selectinload(WarrantyClaim.vehicle),
                                         selectinload(WarrantyClaim.mechanic), selectinload(WarrantyClaim.job_card))
    return list((await db.execute(stmt.where(*where).order_by(WarrantyClaim.created_at.desc()))).scalars().all())


def _part_failures(claims: list[WarrantyClaim]) -> list[dict]:
    counts: dict[str, dict] = defaultdict(lambda: {"count": 0, "vehicles": set(), "amount": 0.0})
    for c in claims:
        name = c.part.name if c.part else (c.reported_part_number or "Unknown part")
        counts[name]["count"] += 1
        counts[name]["vehicles"].add(c.vehicle.model)
        counts[name]["amount"] += _amount(c.claim_amount)
    rows = [{"part": k, "count": v["count"], "models": sorted(v["vehicles"]), "amount": v["amount"]} for k, v in counts.items()]
    return sorted(rows, key=lambda r: -r["count"])[:6]


def _brief(c: WarrantyClaim) -> dict:
    return {"claim_number": c.claim_number, "job_number": c.job_card.job_number if c.job_card else None,
            "registration_number": c.vehicle.registration_number or c.vehicle.vin, "model": c.vehicle.model,
            "customer_name": c.vehicle.customer_name, "part": c.part.name if c.part else c.reported_part_number,
            "mechanic": c.mechanic.full_name if c.mechanic else None, "stage": c.stage, "verdict": c.verdict,
            "amount": _amount(c.claim_amount), "created_at": c.created_at}


def _monthly(claims: list[WarrantyClaim], months: int = 6) -> list[dict]:
    today = date.today()
    keys = []
    y, m = today.year, today.month
    for _ in range(months):
        keys.append(f"{y:04d}-{m:02d}")
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    count = Counter(c.created_at.strftime("%Y-%m") for c in claims)
    return [{"month": k, "count": count.get(k, 0)} for k in reversed(keys)]


@router.get("/dashboard/role", summary="The signed-in role's dashboard")
async def role_dashboard(db: AsyncSession = Depends(get_db), user: Principal = Depends(current_user)) -> dict:
    if user.role == "mechanic":
        mech = (await db.execute(select(Mechanic).where(Mechanic.employee_code == user.mechanic_code))).scalar_one_or_none()
        mine = await _claims(db, WarrantyClaim.mechanic_id == (mech.id if mech else None))
        dealer = await _dealer_id(db, user)
        open_jobs = (await db.execute(select(func.count()).select_from(JobCard).where(
            JobCard.status == JobCardStatus.OPEN.value, *( [JobCard.dealership_id == dealer] if dealer else [])))).scalar_one()
        return {
            "role": "mechanic",
            "services_done": len(mine),
            "open_job_cards": open_jobs,
            "questions_waiting": sum(c.stage == S.INFO_FROM_MECHANIC.value for c in mine),
            "by_stage": dict(Counter(c.stage for c in mine)),
            "by_verdict": dict(Counter(c.verdict or "UNKNOWN" for c in mine)),
            "warranty_value": sum(_amount(c.claim_amount) for c in mine if c.verdict == "WARRANTY"),
            "monthly": _monthly(mine),
            "repeated_failures": [r for r in _part_failures(mine) if r["count"] >= 1],
            "recent": [_brief(c) for c in mine[:8]],
        }

    if user.role == "showroom":
        dealer = await _dealer_id(db, user)
        scope = [WarrantyClaim.dealership_id == dealer] if dealer else []
        claims = await _claims(db, *scope)
        vscope = [Vehicle.dealership_id == dealer] if dealer else []
        stock = (await db.execute(select(func.count()).select_from(Vehicle).where(Vehicle.sale_date.is_(None), *vscope))).scalar_one()
        month_start = date.today().replace(day=1)
        sold_month = (await db.execute(select(func.count()).select_from(Vehicle).where(Vehicle.sale_date >= month_start, *vscope))).scalar_one()
        open_jobs = (await db.execute(select(func.count()).select_from(JobCard).where(
            JobCard.status == JobCardStatus.OPEN.value, *([JobCard.dealership_id == dealer] if dealer else [])))).scalar_one()
        stage = Counter(c.stage for c in claims)
        return {
            "role": "showroom",
            "in_stock": stock, "sold_this_month": sold_month, "open_tickets": open_jobs,
            "awaiting_decision": stage.get(S.AWAITING_DEALER.value, 0),
            "with_mechanic": stage.get(S.INFO_FROM_MECHANIC.value, 0),
            "manufacturer_questions": stage.get(S.INFO_FROM_DEALER.value, 0),
            "with_manufacturer": stage.get(S.WITH_MANUFACTURER.value, 0),
            "reimbursed": sum(_amount(c.reimbursed_amount) for c in claims),
            "reimbursed_count": sum(1 for c in claims if c.reimbursed_amount),
            "customer_pay": stage.get(S.CUSTOMER_PAY.value, 0),
            "by_stage": dict(stage),
            "by_verdict": dict(Counter(c.verdict or "UNKNOWN" for c in claims)),
            "part_failures": _part_failures(claims),
            "mechanics": [{"mechanic": k, "reports": v} for k, v in Counter(c.mechanic.full_name for c in claims if c.mechanic).most_common(5)],
            "recent": [_brief(c) for c in claims[:8]],
        }

    # manufacturer
    claims = await _claims(db)
    stage = Counter(c.stage for c in claims)
    suppliers = await supplier_rows()
    batches = [r for r in await batch_traceability.batch_summary(db, min_fitted=2) if r["vehicles_failed"]][:5]
    return {
        "role": "manufacturer",
        "waiting_for_us": stage.get(S.WITH_MANUFACTURER.value, 0),
        "waiting_amount": sum(_amount(c.claim_amount) for c in claims if c.stage == S.WITH_MANUFACTURER.value),
        "waiting_on_dealers": stage.get(S.INFO_FROM_DEALER.value, 0) + stage.get(S.INFO_FROM_MECHANIC.value, 0),
        "reimbursed": sum(_amount(c.reimbursed_amount) for c in claims),
        "recovered": sum(r["recovered"] for r in suppliers),
        "supplier_paid": sum(r["paid"] for r in suppliers),
        "supplier_owed": sum(r["owed"] for r in suppliers),
        "supplier_disputed": sum(r["disputed_count"] for r in suppliers),
        "suppliers": suppliers,
        "rejected": stage.get(S.REJECTED.value, 0),
        "by_stage": dict(stage),
        "dealerships": await dealership_rows(),
        "part_failures": _part_failures([c for c in claims if c.stage in (S.WITH_MANUFACTURER.value, S.REIMBURSED.value)]),
        "batches": batches,
        "recent": [_brief(c) for c in claims if c.stage in (S.WITH_MANUFACTURER.value, S.INFO_FROM_DEALER.value)][:8],
    }
