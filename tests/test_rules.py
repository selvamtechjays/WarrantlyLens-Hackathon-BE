from datetime import date
from decimal import Decimal

from app.domain import rules
from app.models.enums import ExceptionReason


def test_recovery_amount_matches_contract():
    costs = rules.compute_claim_costs(Decimal("3500"), Decimal("1.0"), Decimal("1000"))
    assert costs.total == Decimal("4500.00")
    result = rules.assess_supplier_recovery(
        contract_number="SC-1", valid_from=date(2020, 1, 1), valid_to=date(2030, 1, 1), coverage_months=36,
        coverage_km=80000, part_recovery_pct=Decimal(100), labour_recovery_pct=Decimal(70), claim_window_days=60,
        excluded_causes=["ACCIDENT_DAMAGE"], fitted_on=date(2025, 10, 1), repair_date=date(2026, 12, 5),
        odometer_km=43000, cause_category="PREMATURE_WEAR", part_cost=costs.part_cost, labour_cost=costs.labour_cost,
    )
    assert result.eligible
    assert result.recoverable_amount == Decimal("4200.00")
    assert result.submit_by == date(2027, 2, 3)


def test_recovery_excluded_cause_and_expired_coverage():
    result = rules.assess_supplier_recovery(
        contract_number="SC-1", valid_from=date(2020, 1, 1), valid_to=date(2030, 1, 1), coverage_months=12,
        coverage_km=80000, part_recovery_pct=Decimal(100), labour_recovery_pct=Decimal(70), claim_window_days=60,
        excluded_causes=["ACCIDENT_DAMAGE"], fitted_on=date(2024, 1, 1), repair_date=date(2026, 12, 5),
        odometer_km=43000, cause_category="ACCIDENT_DAMAGE", part_cost=Decimal(1), labour_cost=Decimal(1),
    )
    assert not result.eligible
    assert len(result.ineligibility_reasons) == 2
    assert result.recoverable_amount == Decimal("0.00")


def test_customer_warranty_period_and_mileage():
    w = rules.assess_customer_warranty(
        plan_name="Std", start_date=date(2023, 1, 31), duration_months=36, km_limit=100000,
        excluded_part_categories=["BRAKES"], part_category="BRAKES", repair_date=date(2026, 2, 1), odometer_km=100001,
    )
    assert w.expiry_date == date(2026, 1, 31)
    assert set(w.reasons) == {
        ExceptionReason.OUT_OF_WARRANTY_PERIOD, ExceptionReason.OUT_OF_WARRANTY_MILEAGE, ExceptionReason.PART_NOT_COVERED,
    }


def test_odometer_plausibility():
    assert rules.assess_odometer(40000, 43000, 60000) is None
    assert "lower" in rules.assess_odometer(40000, 4300, 60000)
    assert rules.assess_odometer(40000, 140000, 60000) is not None


def test_exception_routing():
    covered = rules.WarrantyAssessment(True, "Std", date(2027, 1, 1), 100000, 10, 10)
    reasons = rules.determine_exception_reasons(
        warranty=covered, is_duplicate=True, cause_category="MISUSE", extraction_confidence=0.4,
        claim_amount=Decimal("30000"), odometer_issue=None, low_confidence_threshold=0.6,
        high_value_threshold=Decimal("25000"),
    )
    assert reasons == [
        ExceptionReason.DUPLICATE_CLAIM, ExceptionReason.ACCIDENT_OR_MISUSE, ExceptionReason.LOW_CONFIDENCE, ExceptionReason.HIGH_VALUE,
    ]
