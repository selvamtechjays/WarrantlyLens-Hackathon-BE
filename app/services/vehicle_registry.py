"""Read access to vehicles, build records, warranty policies and supplier contracts."""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from datetime import date, timedelta

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models import SupplierContract, Vehicle, VehicleComponent, WarrantyClaim, WarrantyPolicy
from app.models.enums import ClaimStatus


def normalize_identifier(value: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", value.upper())


@dataclass
class VehicleMatch:
    vehicle: Vehicle | None
    match_quality: str  # exact | partial | none | ambiguous
    candidates: list[Vehicle] = field(default_factory=list)


async def find_vehicle(db: AsyncSession, identifier: str) -> VehicleMatch:
    key = normalize_identifier(identifier)
    if not key:
        return VehicleMatch(None, "none")
    options = selectinload(Vehicle.components).selectinload(VehicleComponent.part)
    supplier_opt = selectinload(Vehicle.components).selectinload(VehicleComponent.supplier)
    stmt = (
        select(Vehicle)
        .options(options, supplier_opt, selectinload(Vehicle.warranty_policies))
        .where(or_(Vehicle.registration_number == key, Vehicle.vin == key))
    )
    vehicle = (await db.execute(stmt)).scalar_one_or_none()
    if vehicle:
        return VehicleMatch(vehicle, "exact")

    # Speech often drops the state/RTO prefix: fall back to a suffix match on the last 4+ characters.
    if len(key) >= 4:
        suffix = key[-4:]
        stmt = (
            select(Vehicle)
            .options(options, supplier_opt, selectinload(Vehicle.warranty_policies))
            .where(or_(Vehicle.registration_number.like(f"%{suffix}"), Vehicle.vin.like(f"%{suffix}")))
        )
        matches = list((await db.execute(stmt)).scalars().all())
        if len(matches) == 1:
            return VehicleMatch(matches[0], "partial", matches)
        if len(matches) > 1:
            return VehicleMatch(None, "ambiguous", matches)
    return VehicleMatch(None, "none")


async def get_vehicle(db: AsyncSession, vehicle_id: uuid.UUID) -> Vehicle | None:
    stmt = (
        select(Vehicle)
        .options(
            selectinload(Vehicle.components).selectinload(VehicleComponent.part),
            selectinload(Vehicle.components).selectinload(VehicleComponent.supplier),
            selectinload(Vehicle.warranty_policies),
        )
        .where(Vehicle.id == vehicle_id)
    )
    return (await db.execute(stmt)).scalar_one_or_none()


@dataclass
class ComponentMatch:
    component: VehicleComponent | None
    candidates: list[VehicleComponent] = field(default_factory=list)


def match_component(components: list[VehicleComponent], description: str) -> ComponentMatch:
    """Deterministically map a spoken part description to a build-record line using part aliases."""
    text = f" {description.lower().strip()} "
    scored: list[tuple[int, VehicleComponent]] = []
    for comp in components:
        best = 0
        for term in [comp.part.name, comp.part.part_number, *(comp.part.aliases or [])]:
            term_l = term.lower().strip()
            if not term_l:
                continue
            if term_l in text or text.strip() in term_l:
                best = max(best, len(term_l))
        if best:
            scored.append((best, comp))
    if not scored:
        return ComponentMatch(None, [])
    scored.sort(key=lambda item: item[0], reverse=True)
    top_score = scored[0][0]
    top = [c for s, c in scored if s == top_score]
    if len(top) == 1:
        return ComponentMatch(top[0], [c for _, c in scored])
    return ComponentMatch(None, top)


def active_policy(vehicle: Vehicle) -> WarrantyPolicy | None:
    if not vehicle.warranty_policies:
        return None
    # Latest-ending policy wins (extended warranty supersedes standard).
    return max(vehicle.warranty_policies, key=lambda p: (p.start_date, p.duration_months))


async def find_supplier_contract(
    db: AsyncSession, supplier_id: uuid.UUID, part_category: str, fitted_on: date
) -> SupplierContract | None:
    stmt = (
        select(SupplierContract)
        .where(
            SupplierContract.supplier_id == supplier_id,
            SupplierContract.part_category == part_category,
        )
        .order_by(SupplierContract.valid_from.desc())
    )
    contracts = list((await db.execute(stmt)).scalars().all())
    for contract in contracts:
        if contract.valid_from <= fitted_on <= contract.valid_to:
            return contract
    return contracts[0] if contracts else None


async def find_duplicate_claims(
    db: AsyncSession,
    *,
    vehicle_id: uuid.UUID,
    part_id: uuid.UUID,
    repair_date: date,
    window_days: int,
) -> list[WarrantyClaim]:
    """A duplicate is a filed or under-review claim for the same part on the same vehicle within the window."""
    since = repair_date - timedelta(days=window_days)
    stmt = select(WarrantyClaim).where(
        WarrantyClaim.vehicle_id == vehicle_id,
        WarrantyClaim.part_id == part_id,
        WarrantyClaim.repair_date >= since,
        WarrantyClaim.status.in_([ClaimStatus.FILED.value, ClaimStatus.PENDING_REVIEW.value]),
    )
    return list((await db.execute(stmt)).scalars().all())
