"""Reference data lookups (mechanics, vehicles + build records, suppliers + contracts)."""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.db.session import get_db
from app.models import Mechanic, Supplier, Vehicle, VehicleComponent
from app.services.vehicle_registry import active_policy, find_vehicle

router = APIRouter(prefix="/reference", tags=["reference"])


@router.get("/mechanics")
async def mechanics(db: AsyncSession = Depends(get_db)) -> list[dict]:
    rows = (await db.execute(select(Mechanic).order_by(Mechanic.employee_code))).scalars().all()
    return [
        {"employee_code": m.employee_code, "full_name": m.full_name, "workshop": m.workshop, "preferred_language": m.preferred_language}
        for m in rows
    ]


@router.get("/vehicles")
async def vehicles(db: AsyncSession = Depends(get_db)) -> list[dict]:
    rows = (await db.execute(select(Vehicle).options(selectinload(Vehicle.warranty_policies)).order_by(Vehicle.registration_number))).scalars().all()
    out = []
    for v in rows:
        policy = active_policy(v)
        out.append({
            "registration_number": v.registration_number, "vin": v.vin, "model": v.model, "variant": v.variant,
            "sale_date": v.sale_date.isoformat() if v.sale_date else None, "last_recorded_odometer_km": v.last_recorded_odometer_km,
            "warranty_plan": policy.plan_name if policy else None,
        })
    return out


@router.get("/vehicles/{identifier}/build-record")
async def build_record(identifier: str, db: AsyncSession = Depends(get_db)) -> dict:
    match = await find_vehicle(db, identifier)
    if match.vehicle is None:
        raise HTTPException(404, "Vehicle not found")
    v = match.vehicle
    return {
        "registration_number": v.registration_number,
        "vin": v.vin,
        "model": v.model,
        "build_date": v.build_date.isoformat(),
        "components": [
            {
                "part_name": c.part.name, "part_number": c.part.part_number, "category": c.part.category,
                "supplier": c.supplier.name, "batch_code": c.batch_code, "serial_number": c.serial_number,
                "fitted_on": c.fitted_on.isoformat(),
            }
            for c in sorted(v.components, key=lambda c: c.part.part_number)
        ],
    }


@router.get("/suppliers")
async def suppliers(db: AsyncSession = Depends(get_db)) -> list[dict]:
    rows = (await db.execute(select(Supplier).options(selectinload(Supplier.contracts)).order_by(Supplier.code))).scalars().all()
    return [
        {
            "code": s.code, "name": s.name, "preferred_language": s.preferred_language,
            "contracts": [
                {
                    "contract_number": c.contract_number, "part_category": c.part_category,
                    "coverage_months": c.coverage_months, "coverage_km": c.coverage_km,
                    "part_recovery_pct": str(c.part_recovery_pct), "labour_recovery_pct": str(c.labour_recovery_pct),
                    "claim_window_days": c.claim_window_days,
                }
                for c in s.contracts
            ],
        }
        for s in rows
    ]
