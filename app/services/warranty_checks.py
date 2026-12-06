"""The claim checked against the manufacturer's warranty contract, one check at a time.

Used by the showroom agent (free under warranty or customer pays?) and the manufacturer agent (verify before
reimbursing), so both see the same checks with the same wording.
"""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.domain import part_evidence
from app.models import Vehicle, WarrantyClaim
from app.models.enums import CauseCategory, ClaimStage
from app.services import vehicle_registry

REPEAT_WINDOW_DAYS = 90
EXCLUDED_CAUSES = (CauseCategory.ACCIDENT_DAMAGE.value, CauseCategory.MISUSE.value)


async def claim_checks(db: AsyncSession, claim: WarrantyClaim) -> dict:
    vehicle = (await db.execute(select(Vehicle).options(selectinload(Vehicle.warranty_policies))
                                .where(Vehicle.id == claim.vehicle_id))).scalar_one()
    part = claim.__dict__.get("part")
    repeats = (await db.execute(select(WarrantyClaim.claim_number).where(
        WarrantyClaim.vehicle_id == claim.vehicle_id, WarrantyClaim.id != claim.id, WarrantyClaim.part_id == claim.part_id,
        WarrantyClaim.part_id.is_not(None), WarrantyClaim.stage != ClaimStage.VOIDED.value,
        WarrantyClaim.repair_date >= claim.repair_date - timedelta(days=REPEAT_WINDOW_DAYS),
        WarrantyClaim.repair_date <= claim.repair_date))).scalars().all()

    policy = vehicle_registry.active_policy(vehicle)
    until = policy.start_date + timedelta(days=round(policy.duration_months * 30.44)) if policy else None
    category = part.category if part else None
    excluded_parts = list(policy.excluded_part_categories or []) if policy else []
    required = part_evidence.for_category(category)
    answers = dict(claim.part_evidence or {})
    gaps = part_evidence.missing(required, answers)
    cause = (claim.cause_category or "").replace("_", " ").lower()

    checks = [
        {"check": "Warranty period", "ok": bool(until and claim.repair_date <= until),
         "detail": (f"{policy.plan_name}: sold {vehicle.sale_date.isoformat() if vehicle.sale_date else '-'}, "
                    f"valid till {until.isoformat()}; repaired {claim.repair_date.isoformat()}") if policy else "No warranty policy on this vehicle"},
        {"check": "Mileage", "ok": bool(policy and claim.odometer_km is not None and claim.odometer_km <= policy.km_limit),
         "detail": f"{claim.odometer_km:,} km of {policy.km_limit:,} km allowed" if policy and claim.odometer_km is not None else "Odometer or limit missing"},
        {"check": "Part covered", "ok": bool(part) and category not in excluded_parts,
         "detail": (f"{part.name} ({category.replace('_', ' ').lower()})" + (" is excluded by the warranty" if category in excluded_parts else " is covered"))
                   if part else "Failed part not identified"},
        {"check": "Cause", "ok": claim.cause_category not in EXCLUDED_CAUSES,
         "detail": f"{cause or 'not given'}" + (": accident and misuse are not covered" if claim.cause_category in EXCLUDED_CAUSES else ": a part failure, covered")},
        {"check": "Mechanic evidence", "ok": not gaps,
         "detail": ("; ".join(f"{e['label']}: {e['value']}" for e in part_evidence.labelled(required, answers) if e["value"]) or "None recorded")
                   if not gaps else "Missing: " + ", ".join(g["label"] for g in gaps)},
        {"check": "Repeat repair", "ok": not repeats,
         "detail": f"Same part claimed in the last {REPEAT_WINDOW_DAYS} days: {', '.join(repeats)}" if repeats
                   else f"No repeat claim for this part in {REPEAT_WINDOW_DAYS} days"},
    ]
    contract = {
        "plan": policy.plan_name if policy else None,
        "valid_till": until.isoformat() if until else None,
        "km_limit": policy.km_limit if policy else None,
        "excluded_parts": [p.replace("_", " ").lower() for p in excluded_parts],
        "excluded_causes": ["accident damage", "misuse"],
    }
    return {"checks": checks, "failed_checks": [c["check"] for c in checks if not c["ok"]], "warranty_contract": contract,
            "part_evidence": part_evidence.labelled(required, answers)}
