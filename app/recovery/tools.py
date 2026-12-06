"""Recovery agent tools. Every lookup, date check, contract rule and money calculation is done here, in code.

Tools take IDs and look the facts up themselves, so the model never copies a number or date between steps.
Each returns a plain JSON-safe dict.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.domain import rules
from app.models import Part, SupplierRecovery, Vehicle, VehicleComponent, WarrantyClaim
from app.models.enums import RecoveryStatus
from app.services import vehicle_registry

# A recovery in any of these states means the repair has already been claimed from the supplier.
ACTIVE_RECOVERY = {
    RecoveryStatus.PENDING_APPROVAL.value,
    RecoveryStatus.SUBMITTED_TO_SUPPLIER.value,
    RecoveryStatus.RECOVERED.value,
}


def _num(v: Decimal | None) -> float | None:
    return None if v is None else float(v)


def months_between(start: date, end: date) -> int:
    months = (end.year - start.year) * 12 + (end.month - start.month)
    return months - 1 if end.day < start.day else months


async def _claim(db: AsyncSession, claim_id: str) -> WarrantyClaim | None:
    stmt = (
        select(WarrantyClaim)
        .where(WarrantyClaim.claim_number == claim_id.strip().upper())
        .options(selectinload(WarrantyClaim.vehicle), selectinload(WarrantyClaim.part))
    )
    return (await db.execute(stmt)).scalar_one_or_none()


async def _component(db: AsyncSession, vehicle_id, part_number: str) -> VehicleComponent | None:
    stmt = (
        select(VehicleComponent)
        .join(Part, Part.id == VehicleComponent.part_id)
        .where(VehicleComponent.vehicle_id == vehicle_id, Part.part_number == part_number.strip().upper())
        .options(selectinload(VehicleComponent.part), selectinload(VehicleComponent.supplier))
    )
    return (await db.execute(stmt)).scalars().first()


class RecoveryTools:
    """Tool implementations bound to one DB session (one agent run)."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def get_claim(self, claim_id: str) -> dict:
        claim = await _claim(self.db, claim_id)
        if claim is None:
            return {"found": False, "claim_id": claim_id}
        part_number = claim.part.part_number if claim.part else claim.reported_part_number
        return {
            "found": True,
            "claim_id": claim.claim_number,
            "source": claim.source,
            "vehicle_id": claim.vehicle.registration_number,
            "part_number": part_number,
            "mechanic_note": claim.failure_description,
            "cause_category": claim.cause_category,
            "failure_date": claim.repair_date.isoformat(),
            "odometer_km": claim.odometer_km,
            "parts_cost": _num(claim.part_cost),
            "labour_cost": _num(claim.labour_cost),
        }

    async def get_vehicle_history(self, claim_id: str) -> dict:
        claim = await _claim(self.db, claim_id)
        if claim is None:
            return {"found": False, "claim_id": claim_id}
        stmt = (
            select(Vehicle)
            .where(Vehicle.id == claim.vehicle_id)
            .options(selectinload(Vehicle.components).selectinload(VehicleComponent.part))
        )
        vehicle = (await self.db.execute(stmt)).scalar_one_or_none()
        if vehicle is None:
            return {"found": False, "claim_id": claim_id}
        claims = (
            await self.db.execute(
                select(WarrantyClaim)
                .where(WarrantyClaim.vehicle_id == vehicle.id)
                .options(selectinload(WarrantyClaim.part), selectinload(WarrantyClaim.recovery))
                .order_by(WarrantyClaim.repair_date)
            )
        ).scalars().all()
        return {
            "found": True,
            "vehicle_id": vehicle.registration_number,
            "model": vehicle.model,
            "sale_date": vehicle.sale_date.isoformat(),
            "build_record": [
                {"part_number": c.part.part_number, "component": c.part.name}
                for c in sorted(vehicle.components, key=lambda c: c.part.part_number)
            ],
            "previous_claims": [
                {
                    "claim_id": c.claim_number,
                    "failure_date": c.repair_date.isoformat(),
                    "part_number": c.part.part_number if c.part else c.reported_part_number,
                    "recovery_status": c.recovery.status if c.recovery else None,
                }
                for c in claims
            ],
        }

    async def check_recovery_history(self, claim_id: str, part_number: str) -> dict:
        claim = await _claim(self.db, claim_id)
        if claim is None:
            return {"found": False, "claim_id": claim_id}
        stmt = (
            select(WarrantyClaim, SupplierRecovery)
            .join(SupplierRecovery, SupplierRecovery.claim_id == WarrantyClaim.id)
            .join(Part, Part.id == WarrantyClaim.part_id)
            .where(
                WarrantyClaim.vehicle_id == claim.vehicle_id,
                WarrantyClaim.id != claim.id,
                WarrantyClaim.repair_date == claim.repair_date,
                Part.part_number == part_number.strip().upper(),
                SupplierRecovery.status.in_(ACTIVE_RECOVERY),
            )
        )
        rows = (await self.db.execute(stmt)).all()
        matches = [
            {"claim_id": c.claim_number, "recovery_id": r.recovery_number, "amount": _num(r.recoverable_amount),
             "status": r.status, "failure_date": c.repair_date.isoformat()}
            for c, r in rows
        ]
        return {"found": True, "already_recovered": bool(matches), "matches": matches}

    async def find_supplier(self, claim_id: str, part_number: str) -> dict:
        claim = await _claim(self.db, claim_id)
        if claim is None:
            return {"status": "CLAIM_NOT_FOUND", "claim_id": claim_id}
        pn = part_number.strip().upper()
        part = (await self.db.execute(select(Part).where(Part.part_number == pn))).scalar_one_or_none()
        if part is None:
            return {"status": "UNKNOWN_PART", "part_number": part_number}
        base = {"part_number": part.part_number, "component": part.name}
        if part.in_house:
            return {"status": "IN_HOUSE_PART", **base, "supplier": None}
        comp = await _component(self.db, claim.vehicle_id, pn)
        if comp is None:
            return {"status": "NOT_FITTED_TO_VEHICLE", **base}
        return {
            "status": "FOUND",
            **base,
            "supplier": comp.supplier.name,
            "supplier_code": comp.supplier.code,
            "batch_code": comp.batch_code,
            "serial_number": comp.serial_number,
            "fitted_on": comp.fitted_on.isoformat(),
        }

    async def check_supplier_contract(self, claim_id: str, part_number: str) -> dict:
        claim = await _claim(self.db, claim_id)
        if claim is None:
            return {"status": "CLAIM_NOT_FOUND", "claim_id": claim_id}
        pn = part_number.strip().upper()
        part = (await self.db.execute(select(Part).where(Part.part_number == pn))).scalar_one_or_none()
        if part is None:
            return {"status": "UNKNOWN_PART", "part_number": part_number}
        base = {"part_number": part.part_number, "component": part.name}
        if part.in_house:
            return {"status": "IN_HOUSE_PART", **base, "supplier": None}
        comp = await _component(self.db, claim.vehicle_id, pn)
        if comp is None:
            return {"status": "NOT_FITTED_TO_VEHICLE", **base}
        supplier = comp.supplier.name
        contract = await vehicle_registry.find_supplier_contract(self.db, comp.supplier_id, part.category, comp.fitted_on)
        if contract is None:
            return {"status": "NO_CONTRACT", **base, "supplier": supplier}

        window_end = rules.add_months(comp.fitted_on, contract.coverage_months)
        assessment = rules.assess_supplier_recovery(
            contract_number=contract.contract_number,
            valid_from=contract.valid_from,
            valid_to=contract.valid_to,
            coverage_months=contract.coverage_months,
            coverage_km=contract.coverage_km,
            part_recovery_pct=contract.part_recovery_pct,
            labour_recovery_pct=contract.labour_recovery_pct,
            claim_window_days=contract.claim_window_days,
            excluded_causes=contract.excluded_causes or [],
            labour_cap=contract.labour_cap,
            fitted_on=comp.fitted_on,
            repair_date=claim.repair_date,
            odometer_km=claim.odometer_km,
            cause_category=claim.cause_category,
            part_cost=claim.part_cost,
            labour_cost=claim.labour_cost,
        )
        result = {
            **base,
            "supplier": supplier,
            "contract_number": contract.contract_number,
            "coverage_months": contract.coverage_months,
            "coverage_km": contract.coverage_km,
            "fitted_on": comp.fitted_on.isoformat(),
            "failure_date": claim.repair_date.isoformat(),
            "window_end": window_end.isoformat(),
            "months_in_service": months_between(comp.fitted_on, claim.repair_date),
        }
        if not assessment.eligible:
            reasons = assessment.ineligibility_reasons
            if any("excluded" in r for r in reasons):
                status = "EXCLUDED_CAUSE"
            elif any("validity" in r for r in reasons):
                status = "NO_CONTRACT"
            else:
                status = "OUTSIDE_WINDOW"
            return {"status": status, **result, "reasons": reasons}
        return {
            "status": "COVERED",
            **result,
            "parts_cost": _num(claim.part_cost),
            "labour_cost": _num(claim.labour_cost),
            "part_recovery_pct": _num(contract.part_recovery_pct),
            "labour_recovery_pct": _num(contract.labour_recovery_pct),
            "labour_cap": _num(contract.labour_cap),
            "part_amount": _num(assessment.part_amount),
            "labour_amount": _num(assessment.labour_amount),
            "amount_owed": _num(assessment.recoverable_amount),
            "submit_by": assessment.submit_by.isoformat() if assessment.submit_by else None,
        }


# Declarations exposed to Gemini (OpenAPI-style schema used by google-genai).
def _obj(props: dict, required: list[str]) -> dict:
    return {"type": "OBJECT", "properties": props, "required": required}


_S = {"type": "STRING"}
TOOL_DECLARATIONS: list[dict] = [
    {"name": "get_claim", "description": "Load a warranty claim: vehicle, part number (may be null or wrong), "
     "mechanic note, failure date, costs.", "parameters": _obj({"claim_id": _S}, ["claim_id"])},
    {"name": "get_vehicle_history", "description": "For the claim's vehicle: the build record (every part fitted, "
     "with part numbers), sale date, and previous claims.", "parameters": _obj({"claim_id": _S}, ["claim_id"])},
    {"name": "check_recovery_history", "description": "Check whether the same repair (same vehicle, part and "
     "failure date) was already recovered from a supplier.",
     "parameters": _obj({"claim_id": _S, "part_number": _S}, ["claim_id", "part_number"])},
    {"name": "find_supplier", "description": "Look the part up in the catalogue and the vehicle's build record: "
     "returns the supplier, batch and serial, or UNKNOWN_PART / IN_HOUSE_PART / NOT_FITTED_TO_VEHICLE.",
     "parameters": _obj({"claim_id": _S, "part_number": _S}, ["claim_id", "part_number"])},
    {"name": "check_supplier_contract", "description": "Find the supplier contract, check the failure is inside "
     "the warranty window, and calculate the amount owed (parts + labour, labour capped by contract).",
     "parameters": _obj({"claim_id": _S, "part_number": _S}, ["claim_id", "part_number"])},
    {"name": "submit_decision", "description": "Submit the final decision. Call exactly once, at the end.",
     "parameters": _obj({
         "claim_id": _S,
         "decision": {"type": "STRING", "enum": ["RECOVER", "NO_RECOVERY", "NEEDS_INFO"]},
         "reason_code": {"type": "STRING", "enum": [
             "COVERED_IN_WINDOW", "OUTSIDE_WARRANTY_WINDOW", "NOT_SUPPLIER_FAULT", "DUPLICATE_CLAIM",
             "IN_HOUSE_PART", "PART_NOT_IDENTIFIED", "NO_CONTRACT", "CLAIM_NOT_FOUND"]},
         "part_number": {"type": "STRING", "nullable": True},
         "supplier": {"type": "STRING", "nullable": True},
         "amount": {"type": "NUMBER", "nullable": True},
         "explanation": _S,
     }, ["claim_id", "decision", "reason_code", "explanation"])},
]
