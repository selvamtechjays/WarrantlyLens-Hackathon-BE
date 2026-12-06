"""Batch Traceability Service.

Answers the questions a quality / warranty manager asks about a supplier batch:
  * Which vehicles have parts from this batch fitted?           (forward trace)
  * Which of them have failed, at what km and age?              (field failures)
  * What is the failure rate versus other batches of the part?  (comparison)
  * How much has been / can be recovered from the supplier?     (money)
  * Which vehicles carry the batch but have not failed yet?     (at-risk list for proactive inspection)
And the reverse: from a failed part on one vehicle back to its supplier, batch, serial and contract.

All figures are computed with SQL + code over the build records; nothing is estimated by a model.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models import Part, SupplierRecovery, Vehicle, VehicleComponent, WarrantyClaim
from app.models.enums import ClaimStatus, RecoveryStatus
from app.services import vehicle_registry

COUNTED_STATUSES = (ClaimStatus.FILED.value, ClaimStatus.PENDING_REVIEW.value)


class TraceabilityNotFound(LookupError):
    pass


def _avg_km(claims) -> int | None:
    km = [c.odometer_km for c in claims if c.odometer_km is not None]
    return round(sum(km) / len(km)) if km else None


def _rate(failures: int, fitted: int) -> float:
    return round(failures / fitted, 4) if fitted else 0.0


async def _components_for(db: AsyncSession, part_number: str | None = None, batch_code: str | None = None) -> list[VehicleComponent]:
    stmt = select(VehicleComponent).options(
        selectinload(VehicleComponent.part), selectinload(VehicleComponent.supplier), selectinload(VehicleComponent.vehicle)
    )
    if part_number:
        stmt = stmt.join(Part, Part.id == VehicleComponent.part_id).where(Part.part_number == part_number.upper())
    if batch_code:
        stmt = stmt.where(VehicleComponent.batch_code == batch_code.upper())
    return list((await db.execute(stmt)).scalars().all())


async def _claims_by_component(db: AsyncSession, component_ids: list) -> dict:
    if not component_ids:
        return {}
    stmt = (
        select(WarrantyClaim)
        .options(selectinload(WarrantyClaim.recovery))
        .where(WarrantyClaim.component_id.in_(component_ids), WarrantyClaim.status.in_(COUNTED_STATUSES))
    )
    grouped: dict = defaultdict(list)
    for claim in (await db.execute(stmt)).scalars().all():
        grouped[claim.component_id].append(claim)
    return grouped


async def batch_summary(db: AsyncSession, part_number: str | None = None, min_fitted: int = 1) -> list[dict]:
    """Failure statistics for every (part, supplier, batch), worst failure rate first."""
    components = await _components_for(db, part_number=part_number)
    claims = await _claims_by_component(db, [c.id for c in components])
    groups: dict[tuple, list[VehicleComponent]] = defaultdict(list)
    for comp in components:
        groups[(comp.part.part_number, comp.supplier.code, comp.batch_code)].append(comp)

    rows = []
    for (pn, supplier_code, batch), comps in groups.items():
        if len(comps) < min_fitted:
            continue
        failed = [c for c in comps if claims.get(c.id)]
        all_claims = [cl for c in failed for cl in claims[c.id]]
        rows.append(
            {
                "part_number": pn,
                "part_name": comps[0].part.name,
                "supplier_code": supplier_code,
                "supplier_name": comps[0].supplier.name,
                "batch_code": batch,
                "vehicles_fitted": len(comps),
                "vehicles_failed": len(failed),
                "failure_rate": _rate(len(failed), len(comps)),
                "average_km_at_failure": _avg_km(all_claims),
            }
        )
    rows.sort(key=lambda r: (-r["failure_rate"], -r["vehicles_failed"], r["part_number"], r["batch_code"]))
    return rows


async def trace_batch(db: AsyncSession, batch_code: str, part_number: str | None = None) -> dict:
    components = await _components_for(db, part_number=part_number, batch_code=batch_code)
    if not components:
        raise TraceabilityNotFound(f"No fitted parts found for batch {batch_code}")
    part_numbers = {c.part.part_number for c in components}
    if len(part_numbers) > 1 and not part_number:
        raise TraceabilityNotFound(f"Batch {batch_code} exists for several parts {sorted(part_numbers)}; pass part_number")

    claims = await _claims_by_component(db, [c.id for c in components])
    today = date.today()
    failed, at_risk = [], []
    recovered = {s.value: Decimal("0") for s in RecoveryStatus}
    for comp in sorted(components, key=lambda c: c.vehicle.registration_number):
        vehicle: Vehicle = comp.vehicle
        base = {
            "registration_number": vehicle.registration_number,
            "vin": vehicle.vin,
            "model": vehicle.model,
            "serial_number": comp.serial_number,
            "fitted_on": comp.fitted_on.isoformat(),
            "months_in_service": round((today - comp.fitted_on).days / 30.4, 1),
        }
        comp_claims = claims.get(comp.id, [])
        if comp_claims:
            for cl in comp_claims:
                rec: SupplierRecovery | None = cl.recovery
                if rec:
                    recovered[rec.status] += rec.recoverable_amount
                failed.append(
                    {
                        **base,
                        "claim_number": cl.claim_number,
                        "claim_status": cl.status,
                        "repair_date": cl.repair_date.isoformat(),
                        "odometer_km": cl.odometer_km,
                        "months_at_failure": round((cl.repair_date - comp.fitted_on).days / 30.4, 1),
                        "failure_description": cl.failure_description,
                        "recovery_number": rec.recovery_number if rec else None,
                        "recovery_status": rec.status if rec else None,
                        "recoverable_amount": str(rec.recoverable_amount) if rec else None,
                    }
                )
        else:
            at_risk.append({**base, "last_recorded_odometer_km": vehicle.last_recorded_odometer_km})

    first = components[0]
    peers = await batch_summary(db, part_number=first.part.part_number)
    peer_rows = [p for p in peers if p["batch_code"] != first.batch_code]
    peer_fitted = sum(p["vehicles_fitted"] for p in peer_rows)
    peer_failed = sum(p["vehicles_failed"] for p in peer_rows)
    failed_vehicles = len({f["registration_number"] for f in failed})
    batch_rate = _rate(failed_vehicles, len(components))
    peer_rate = _rate(peer_failed, peer_fitted)

    return {
        "batch_code": first.batch_code,
        "part": {"part_number": first.part.part_number, "name": first.part.name, "category": first.part.category},
        "supplier": {"code": first.supplier.code, "name": first.supplier.name},
        "vehicles_fitted": len(components),
        "vehicles_failed": failed_vehicles,
        "failure_rate": batch_rate,
        "other_batches_failure_rate": peer_rate,
        "relative_risk": round(batch_rate / peer_rate, 2) if peer_rate else None,
        "average_km_at_failure": round(sum(f["odometer_km"] for f in failed) / len(failed)) if failed else None,
        "recovery_totals": {k: str(v) for k, v in recovered.items()},
        "failures": failed,
        "at_risk_vehicles": at_risk,
        "comparison": peers,
    }


async def trace_vehicle_part(db: AsyncSession, identifier: str, part_description: str) -> dict:
    """Reverse trace: vehicle + spoken part description -> supplier, batch, serial, contract, claims."""
    match = await vehicle_registry.find_vehicle(db, identifier)
    if match.vehicle is None:
        raise TraceabilityNotFound("Vehicle not found")
    cm = vehicle_registry.match_component(match.vehicle.components, part_description)
    if cm.component is None:
        raise TraceabilityNotFound(f"Part '{part_description}' not found or ambiguous in the build record")
    comp = cm.component
    contract = await vehicle_registry.find_supplier_contract(db, comp.supplier_id, comp.part.category, comp.fitted_on)
    claims = (await _claims_by_component(db, [comp.id])).get(comp.id, [])
    return {
        "registration_number": match.vehicle.registration_number,
        "match_quality": match.match_quality,
        "part_number": comp.part.part_number,
        "part_name": comp.part.name,
        "supplier": {"code": comp.supplier.code, "name": comp.supplier.name},
        "batch_code": comp.batch_code,
        "serial_number": comp.serial_number,
        "fitted_on": comp.fitted_on.isoformat(),
        "supplier_contract": (
            {
                "contract_number": contract.contract_number,
                "coverage_months": contract.coverage_months,
                "coverage_km": contract.coverage_km,
                "part_recovery_pct": str(contract.part_recovery_pct),
                "labour_recovery_pct": str(contract.labour_recovery_pct),
            }
            if contract
            else None
        ),
        "claims": [{"claim_number": c.claim_number, "status": c.status, "odometer_km": c.odometer_km} for c in claims],
    }
