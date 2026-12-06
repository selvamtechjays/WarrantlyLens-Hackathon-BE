"""Deterministic warranty business rules.

Everything here is pure (no I/O, no model calls) so it is exact, auditable and unit-testable.
The language model never decides coverage or amounts; it only relays what these rules return.
"""

from __future__ import annotations

import calendar
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from app.models.enums import CauseCategory, ExceptionReason

TWO_PLACES = Decimal("0.01")


def money(value: Decimal | int | float | str) -> Decimal:
    return Decimal(str(value)).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def add_months(start: date, months: int) -> date:
    month_index = start.month - 1 + months
    year = start.year + month_index // 12
    month = month_index % 12 + 1
    day = min(start.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


# --------------------------------------------------------------------------- costs


@dataclass(frozen=True)
class ClaimCosts:
    part_cost: Decimal
    labour_hours: Decimal
    labour_cost: Decimal
    total: Decimal


def compute_claim_costs(unit_cost: Decimal, labour_hours: Decimal, labour_rate: Decimal) -> ClaimCosts:
    part_cost = money(unit_cost)
    labour_cost = money(Decimal(labour_hours) * Decimal(labour_rate))
    return ClaimCosts(part_cost, Decimal(labour_hours), labour_cost, money(part_cost + labour_cost))


# --------------------------------------------------------------------------- customer warranty


@dataclass
class WarrantyAssessment:
    covered: bool
    plan_name: str | None
    expiry_date: date | None
    km_limit: int | None
    days_remaining: int | None
    km_remaining: int | None
    reasons: list[ExceptionReason] = field(default_factory=list)

    def to_dict(self) -> dict:
        data = asdict(self)
        data["expiry_date"] = self.expiry_date.isoformat() if self.expiry_date else None
        data["reasons"] = [r.value for r in self.reasons]
        return data


def assess_customer_warranty(
    *,
    plan_name: str | None,
    start_date: date | None,
    duration_months: int | None,
    km_limit: int | None,
    excluded_part_categories: list[str] | None,
    part_category: str,
    repair_date: date,
    odometer_km: int,
) -> WarrantyAssessment:
    if plan_name is None or start_date is None or duration_months is None or km_limit is None:
        return WarrantyAssessment(False, None, None, None, None, None, [ExceptionReason.NO_WARRANTY_POLICY])

    expiry = add_months(start_date, duration_months)
    reasons: list[ExceptionReason] = []
    if repair_date > expiry:
        reasons.append(ExceptionReason.OUT_OF_WARRANTY_PERIOD)
    if odometer_km > km_limit:
        reasons.append(ExceptionReason.OUT_OF_WARRANTY_MILEAGE)
    if part_category in (excluded_part_categories or []):
        reasons.append(ExceptionReason.PART_NOT_COVERED)

    return WarrantyAssessment(
        covered=not reasons,
        plan_name=plan_name,
        expiry_date=expiry,
        km_limit=km_limit,
        days_remaining=(expiry - repair_date).days,
        km_remaining=km_limit - odometer_km,
        reasons=reasons,
    )


# --------------------------------------------------------------------------- supplier recovery


@dataclass
class RecoveryAssessment:
    eligible: bool
    contract_number: str | None
    part_recovery_pct: Decimal
    labour_recovery_pct: Decimal
    part_amount: Decimal
    labour_amount: Decimal
    recoverable_amount: Decimal
    submit_by: date | None
    ineligibility_reasons: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "eligible": self.eligible,
            "contract_number": self.contract_number,
            "part_recovery_pct": str(self.part_recovery_pct),
            "labour_recovery_pct": str(self.labour_recovery_pct),
            "part_amount": str(self.part_amount),
            "labour_amount": str(self.labour_amount),
            "recoverable_amount": str(self.recoverable_amount),
            "submit_by": self.submit_by.isoformat() if self.submit_by else None,
            "ineligibility_reasons": self.ineligibility_reasons,
        }


def not_recoverable(reason: str, contract_number: str | None = None) -> RecoveryAssessment:
    zero = money(0)
    return RecoveryAssessment(False, contract_number, zero, zero, zero, zero, zero, None, [reason])


def assess_supplier_recovery(
    *,
    contract_number: str,
    valid_from: date,
    valid_to: date,
    coverage_months: int,
    coverage_km: int,
    part_recovery_pct: Decimal,
    labour_recovery_pct: Decimal,
    claim_window_days: int,
    excluded_causes: list[str],
    fitted_on: date,
    repair_date: date,
    odometer_km: int | None,
    cause_category: str | None,
    part_cost: Decimal,
    labour_cost: Decimal,
    labour_cap: Decimal | None = None,
) -> RecoveryAssessment:
    reasons: list[str] = []
    if not (valid_from <= fitted_on <= valid_to):
        reasons.append("Part was fitted outside the supplier contract validity period")
    if repair_date > add_months(fitted_on, coverage_months):
        reasons.append(f"Failure is beyond the supplier coverage of {coverage_months} months from fitment")
    if odometer_km is not None and odometer_km > coverage_km:
        reasons.append(f"Failure is beyond the supplier coverage of {coverage_km} km")
    if cause_category and cause_category in excluded_causes:
        reasons.append(f"Cause category {cause_category} is excluded by the supplier contract")

    part_pct = Decimal(part_recovery_pct)
    labour_pct = Decimal(labour_recovery_pct)
    if reasons:
        zero = money(0)
        return RecoveryAssessment(False, contract_number, part_pct, labour_pct, zero, zero, zero, None, reasons)

    part_amount = money(Decimal(part_cost) * part_pct / 100)
    labour_amount = money(Decimal(labour_cost) * labour_pct / 100)
    if labour_cap is not None:
        labour_amount = min(labour_amount, money(labour_cap))
    return RecoveryAssessment(
        eligible=True,
        contract_number=contract_number,
        part_recovery_pct=part_pct,
        labour_recovery_pct=labour_pct,
        part_amount=part_amount,
        labour_amount=labour_amount,
        recoverable_amount=money(part_amount + labour_amount),
        submit_by=repair_date + timedelta(days=claim_window_days),
    )


# --------------------------------------------------------------------------- odometer & routing


def assess_odometer(last_recorded_km: int, reported_km: int, max_jump_km: int) -> str | None:
    """Return a human-readable issue when the reported odometer is implausible, else None."""
    if reported_km < 0:
        return "Odometer reading cannot be negative"
    if reported_km < last_recorded_km:
        return (
            f"Reported odometer {reported_km:,} km is lower than the last recorded "
            f"reading of {last_recorded_km:,} km"
        )
    if reported_km - last_recorded_km > max_jump_km:
        return (
            f"Reported odometer {reported_km:,} km is more than {max_jump_km:,} km above "
            f"the last recorded reading of {last_recorded_km:,} km"
        )
    return None


def determine_exception_reasons(
    *,
    warranty: WarrantyAssessment,
    is_duplicate: bool,
    cause_category: str,
    extraction_confidence: float | None,
    claim_amount: Decimal,
    odometer_issue: str | None,
    low_confidence_threshold: float,
    high_value_threshold: Decimal,
) -> list[ExceptionReason]:
    """Every reason that requires a manager to review the claim before it is filed."""
    reasons: list[ExceptionReason] = list(warranty.reasons)
    if is_duplicate:
        reasons.append(ExceptionReason.DUPLICATE_CLAIM)
    if cause_category in (CauseCategory.ACCIDENT_DAMAGE, CauseCategory.MISUSE):
        reasons.append(ExceptionReason.ACCIDENT_OR_MISUSE)
    if extraction_confidence is not None and extraction_confidence < low_confidence_threshold:
        reasons.append(ExceptionReason.LOW_CONFIDENCE)
    if claim_amount > high_value_threshold:
        reasons.append(ExceptionReason.HIGH_VALUE)
    if odometer_issue:
        reasons.append(ExceptionReason.ODOMETER_INCONSISTENT)
    # Preserve order, remove duplicates.
    return list(dict.fromkeys(reasons))


EXCEPTION_DESCRIPTIONS: dict[ExceptionReason, str] = {
    ExceptionReason.OUT_OF_WARRANTY_PERIOD: "Vehicle warranty period has expired",
    ExceptionReason.OUT_OF_WARRANTY_MILEAGE: "Vehicle has exceeded the warranty mileage limit",
    ExceptionReason.PART_NOT_COVERED: "Part category is excluded from the warranty plan",
    ExceptionReason.NO_WARRANTY_POLICY: "No warranty policy found for this vehicle",
    ExceptionReason.DUPLICATE_CLAIM: "A claim for this part on this vehicle already exists",
    ExceptionReason.ACCIDENT_OR_MISUSE: "Failure attributed to accident damage or misuse",
    ExceptionReason.LOW_CONFIDENCE: "Captured details have low extraction confidence",
    ExceptionReason.HIGH_VALUE: "Claim amount exceeds the high-value threshold",
    ExceptionReason.ODOMETER_INCONSISTENT: "Odometer reading is inconsistent with vehicle history",
}


# --------------------------------------------------------------------------- warranty verdict (showroom analysis)

CUSTOMER_PAY_REASONS = {
    ExceptionReason.OUT_OF_WARRANTY_PERIOD, ExceptionReason.OUT_OF_WARRANTY_MILEAGE, ExceptionReason.PART_NOT_COVERED,
    ExceptionReason.NO_WARRANTY_POLICY, ExceptionReason.ACCIDENT_OR_MISUSE,
}
NEED_INFO_REASONS = {ExceptionReason.LOW_CONFIDENCE, ExceptionReason.ODOMETER_INCONSISTENT, ExceptionReason.DUPLICATE_CLAIM}


def warranty_verdict(reasons: list) -> tuple[str, list[str]]:
    """WARRANTY (free, submit to manufacturer), CUSTOMER_PAY (not covered) or NEED_INFO (ask the mechanic).

    Decided only from the warranty terms the manufacturer set and the rule checks; HIGH_VALUE alone is still free.
    """
    found = [ExceptionReason(r) for r in reasons]
    pay = [r for r in found if r in CUSTOMER_PAY_REASONS]
    if pay:
        return "CUSTOMER_PAY", [EXCEPTION_DESCRIPTIONS[r] for r in pay]
    info = [r for r in found if r in NEED_INFO_REASONS]
    if info:
        return "NEED_INFO", [EXCEPTION_DESCRIPTIONS[r] for r in info]
    return "WARRANTY", [EXCEPTION_DESCRIPTIONS[r] for r in found]  # e.g. high value: covered, flagged for attention
