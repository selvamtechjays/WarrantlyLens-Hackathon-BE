"""Supplier portal: the warranty recoveries the manufacturer raised against this supplier, with the evidence, and the
supplier's answer: accept and pay, or dispute with a reason. A supplier sees only its own recoveries and no customer data."""

from datetime import timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.deps import require_role
from app.core.auth import Principal
from app.db.base import utcnow
from app.db.session import get_db
from app.domain import part_evidence
from app.models import Supplier, SupplierContract, SupplierRecovery, VehicleComponent, WarrantyClaim
from app.models.enums import EventActor, EventType, RecoveryStatus
from app.services.audit_trail import record_event

router = APIRouter(prefix="/supplier", tags=["supplier"])
OPEN = (RecoveryStatus.SUBMITTED_TO_SUPPLIER.value,)
VISIBLE = (RecoveryStatus.SUBMITTED_TO_SUPPLIER.value, RecoveryStatus.RECOVERED.value, RecoveryStatus.DISPUTED.value)


class RespondIn(BaseModel):
    action: Literal["ACCEPT", "DISPUTE"]
    note: str | None = None
    payment_reference: str | None = None


async def _supplier(db: AsyncSession, user: Principal) -> Supplier:
    s = (await db.execute(select(Supplier).where(Supplier.code == (user.supplier or "")))).scalar_one_or_none()
    if s is None:
        raise HTTPException(403, "This login is not linked to a supplier")
    return s


def _row(r: SupplierRecovery) -> dict:
    c = r.claim
    comp: VehicleComponent | None = c.component
    contract: SupplierContract | None = r.__dict__.get("contract")
    required = list(contract.evidence_required or []) if contract else part_evidence.for_category(c.part.category if c.part else None)
    months = round((c.repair_date - comp.fitted_on).days / 30.44, 1) if comp else None
    return {
        "recovery_number": r.recovery_number, "status": r.status, "amount": float(r.recoverable_amount),
        "part_amount": float(r.part_amount), "labour_amount": float(r.labour_amount), "supplier_reference": r.supplier_reference,
        "submit_by": r.submit_by.isoformat(), "sent_at": r.decided_at.isoformat() if r.decided_at else None,
        "claim_number": c.claim_number, "part": c.part.name if c.part else c.reported_part_number,
        "part_number": c.part.part_number if c.part else c.reported_part_number,
        "batch_code": c.batch_code, "serial_number": comp.serial_number if comp else None,
        "fitted_on": comp.fitted_on.isoformat() if comp else None, "repair_date": c.repair_date.isoformat(),
        "months_in_service": months, "odometer_km": c.odometer_km, "vehicle_model": c.vehicle.model,
        "failure": c.failure_description, "cause": c.cause_category,
        "evidence": part_evidence.labelled(required, dict(c.part_evidence or {})),
        "contract": {"number": contract.contract_number, "coverage": f"{contract.coverage_months} months / {contract.coverage_km:,} km",
                     "parts_pct": float(contract.part_recovery_pct), "labour_pct": float(contract.labour_recovery_pct),
                     "window_end": (comp.fitted_on + timedelta(days=round(contract.coverage_months * 30.44))).isoformat() if comp else None}
        if contract else None,
        "note": r.supplier_note, "responded_by": r.supplier_responded_by,
        "responded_at": r.supplier_responded_at.isoformat() if r.supplier_responded_at else None,
        "payment_reference": r.payment_reference,
    }


def _query(supplier_id):
    return (select(SupplierRecovery)
            .options(selectinload(SupplierRecovery.claim).selectinload(WarrantyClaim.part),
                     selectinload(SupplierRecovery.claim).selectinload(WarrantyClaim.vehicle),
                     selectinload(SupplierRecovery.claim).selectinload(WarrantyClaim.component),
                     selectinload(SupplierRecovery.contract))
            .where(SupplierRecovery.supplier_id == supplier_id, SupplierRecovery.status.in_(VISIBLE))
            .order_by(SupplierRecovery.decided_at.desc().nullslast(), SupplierRecovery.created_at.desc()))


@router.get("/summary", dependencies=[Depends(require_role("supplier"))])
async def summary(db: AsyncSession = Depends(get_db), user: Principal = Depends(require_role("supplier"))) -> dict:
    s = await _supplier(db, user)
    rows = [_row(r) for r in (await db.execute(_query(s.id))).scalars().all()]
    by_part: dict[str, dict] = {}
    for r in rows:
        p = by_part.setdefault(r["part"], {"part": r["part"], "claims": 0, "amount": 0.0, "batches": set()})
        p["claims"] += 1
        p["amount"] += r["amount"]
        p["batches"].add(r["batch_code"])
    return {
        "supplier": {"code": s.code, "name": s.name},
        "to_pay": sum(r["amount"] for r in rows if r["status"] in OPEN), "open": sum(1 for r in rows if r["status"] in OPEN),
        "paid": sum(r["amount"] for r in rows if r["status"] == RecoveryStatus.RECOVERED.value),
        "disputed": sum(1 for r in rows if r["status"] == RecoveryStatus.DISPUTED.value),
        "by_part": [{**p, "batches": sorted(b for b in p["batches"] if b)} for p in by_part.values()],
        "recent": rows[:6],
    }


@router.get("/recoveries", dependencies=[Depends(require_role("supplier"))])
async def recoveries(db: AsyncSession = Depends(get_db), user: Principal = Depends(require_role("supplier"))) -> list[dict]:
    s = await _supplier(db, user)
    return [_row(r) for r in (await db.execute(_query(s.id))).scalars().all()]


@router.post("/recoveries/{number}/respond", dependencies=[Depends(require_role("supplier"))])
async def respond(number: str, body: RespondIn, db: AsyncSession = Depends(get_db),
                  user: Principal = Depends(require_role("supplier"))) -> dict:
    s = await _supplier(db, user)
    r = (await db.execute(_query(s.id).where(SupplierRecovery.recovery_number == number.strip().upper()))).scalar_one_or_none()
    if r is None:
        raise HTTPException(404, "No such recovery for this supplier")
    if r.status not in OPEN:
        raise HTTPException(409, f"Already answered: {r.status.replace('_', ' ').lower()}")
    note = (body.note or "").strip() or None
    if body.action == "DISPUTE" and not note:
        raise HTTPException(422, "Say why you dispute it; the manufacturer sees the reason.")
    if body.action == "ACCEPT":
        r.status = RecoveryStatus.RECOVERED.value
        r.payment_reference = (body.payment_reference or "").strip() or f"PAY-{r.recovery_number}"
    else:
        r.status = RecoveryStatus.DISPUTED.value
    r.supplier_note, r.supplier_responded_by, r.supplier_responded_at = note, user.name, utcnow()
    claim_id = r.claim_id
    await db.commit()
    verb = "accepted and paid" if body.action == "ACCEPT" else "disputed"
    await record_event(EventType.RECOVERY_REVIEWED, EventActor.SYSTEM, f"{s.name} {verb} {r.recovery_number}" + (f": {note}" if note else ""),
                       claim_id=claim_id, payload={"recovery": r.recovery_number, "action": body.action})
    r = (await db.execute(_query(s.id).where(SupplierRecovery.recovery_number == r.recovery_number)
                          .execution_options(populate_existing=True))).scalar_one()
    return _row(r)
