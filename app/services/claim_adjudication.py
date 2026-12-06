"""Claim adjudication: run every deterministic check against a captured claim and decide its route."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.domain import rules
from app.domain.rules import ClaimCosts, RecoveryAssessment, WarrantyAssessment
from app.models import Part, SupplierContract, Vehicle, VehicleComponent, WarrantyClaim
from app.models.enums import ExceptionReason
from app.services import vehicle_registry


class AdjudicationError(ValueError):
    """Raised when the claim cannot be adjudicated because required data is missing."""


@dataclass
class AdjudicationInput:
    vehicle_id: uuid.UUID
    component_id: uuid.UUID
    odometer_km: int
    cause_category: str
    extraction_confidence: float | None
    repair_date: date


@dataclass
class AdjudicationResult:
    vehicle: Vehicle
    component: VehicleComponent
    part: Part
    costs: ClaimCosts
    warranty: WarrantyAssessment
    duplicates: list[WarrantyClaim]
    odometer_issue: str | None
    contract: SupplierContract | None
    recovery: RecoveryAssessment
    exception_reasons: list[ExceptionReason] = field(default_factory=list)

    @property
    def requires_manager_review(self) -> bool:
        return bool(self.exception_reasons)

    @property
    def route(self) -> str:
        return "MANAGER_REVIEW" if self.requires_manager_review else "AUTO_FILE"

    def to_dict(self) -> dict:
        return {
            "route": self.route,
            "verdict": rules.warranty_verdict(self.exception_reasons)[0],
            "exception_reasons": [r.value for r in self.exception_reasons],
            "exception_descriptions": [rules.EXCEPTION_DESCRIPTIONS[r] for r in self.exception_reasons],
            "costs": {
                "part_cost": str(self.costs.part_cost),
                "labour_hours": str(self.costs.labour_hours),
                "labour_cost": str(self.costs.labour_cost),
                "claim_amount": str(self.costs.total),
                "currency": get_settings().currency,
            },
            "customer_warranty": self.warranty.to_dict(),
            "duplicate_claims": [
                {"claim_number": c.claim_number, "status": c.status, "repair_date": c.repair_date.isoformat()}
                for c in self.duplicates
            ],
            "odometer_issue": self.odometer_issue,
            "supplier_recovery": self.recovery.to_dict(),
        }


async def assess_recovery_for(
    db: AsyncSession,
    *,
    component: VehicleComponent,
    part: Part,
    repair_date: date,
    odometer_km: int,
    cause_category: str,
    part_cost: Decimal,
    labour_cost: Decimal,
) -> tuple[SupplierContract | None, RecoveryAssessment]:
    contract = await vehicle_registry.find_supplier_contract(
        db, component.supplier_id, part.category, component.fitted_on
    )
    if contract is None:
        return None, rules.not_recoverable("No supplier contract covers this part category")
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
        fitted_on=component.fitted_on,
        repair_date=repair_date,
        odometer_km=odometer_km,
        cause_category=cause_category,
        part_cost=part_cost,
        labour_cost=labour_cost,
    )
    return contract, assessment


def assess_warranty_for(vehicle: Vehicle, part: Part, repair_date: date, odometer_km: int) -> WarrantyAssessment:
    policy = vehicle_registry.active_policy(vehicle)
    return rules.assess_customer_warranty(
        plan_name=policy.plan_name if policy else None,
        start_date=policy.start_date if policy else None,
        duration_months=policy.duration_months if policy else None,
        km_limit=policy.km_limit if policy else None,
        excluded_part_categories=policy.excluded_part_categories if policy else None,
        part_category=part.category,
        repair_date=repair_date,
        odometer_km=odometer_km,
    )


async def adjudicate(db: AsyncSession, data: AdjudicationInput) -> AdjudicationResult:
    settings = get_settings()
    vehicle = await vehicle_registry.get_vehicle(db, data.vehicle_id)
    if vehicle is None:
        raise AdjudicationError("Vehicle not found")
    component = next((c for c in vehicle.components if c.id == data.component_id), None)
    if component is None:
        raise AdjudicationError("Component is not part of this vehicle's build record")
    part = component.part

    costs = rules.compute_claim_costs(part.unit_cost, part.standard_labour_hours, settings.workshop_labour_rate_per_hour)
    warranty = assess_warranty_for(vehicle, part, data.repair_date, data.odometer_km)
    duplicates = await vehicle_registry.find_duplicate_claims(
        db,
        vehicle_id=vehicle.id,
        part_id=part.id,
        repair_date=data.repair_date,
        window_days=settings.duplicate_window_days,
    )
    odometer_issue = rules.assess_odometer(
        vehicle.last_recorded_odometer_km, data.odometer_km, settings.max_plausible_odometer_jump_km
    )
    contract, recovery = await assess_recovery_for(
        db,
        component=component,
        part=part,
        repair_date=data.repair_date,
        odometer_km=data.odometer_km,
        cause_category=data.cause_category,
        part_cost=costs.part_cost,
        labour_cost=costs.labour_cost,
    )
    exceptions = rules.determine_exception_reasons(
        warranty=warranty,
        is_duplicate=bool(duplicates),
        cause_category=data.cause_category,
        extraction_confidence=data.extraction_confidence,
        claim_amount=costs.total,
        odometer_issue=odometer_issue,
        low_confidence_threshold=settings.low_confidence_threshold,
        high_value_threshold=settings.high_value_claim_threshold,
    )
    return AdjudicationResult(
        vehicle=vehicle,
        component=component,
        part=part,
        costs=costs,
        warranty=warranty,
        duplicates=duplicates,
        odometer_issue=odometer_issue,
        contract=contract,
        recovery=recovery,
        exception_reasons=exceptions,
    )
