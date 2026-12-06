"""Map ORM entities to API schemas (keeps routes thin)."""

from app.models import ApprovalRequest, SupplierRecovery, WarrantyClaim
from app.schemas import ApprovalRequestOut, SupplierRecoveryOut, WarrantyClaimDetailOut, WarrantyClaimOut


def recovery_out(recovery: SupplierRecovery, claim_number: str | None = None) -> SupplierRecoveryOut:
    out = SupplierRecoveryOut.model_validate(recovery)
    out.claim_number = claim_number
    out.supplier_name = recovery.supplier.name if "supplier" in recovery.__dict__ and recovery.supplier else None
    return out


MECHANIC_STATUS = {
    "AWAITING_DEALER": "With the showroom", "INFO_FROM_MECHANIC": "Question for you", "CUSTOMER_PAY": "Customer pays",
    "WITH_MANUFACTURER": "Submitted for warranty", "INFO_FROM_DEALER": "Submitted for warranty", "REIMBURSED": "Warranty approved",
    "REJECTED": "Closed", "VOIDED": "Voided",
}


def claim_out(claim: WarrantyClaim, detail: bool = False, supplier_view: bool = True, mechanic_view: bool = False) -> WarrantyClaimOut:
    """supplier_view=False hides the supplier, batch and recovery (only the manufacturer sees those).
    mechanic_view=True also hides everything after the showroom: the mechanic sees the status, not the money or names."""
    data = dict(
        id=claim.id,
        claim_number=claim.claim_number,
        status=claim.status,
        registration_number=claim.vehicle.registration_number or claim.vehicle.vin,
        vehicle_model=claim.vehicle.model,
        source=claim.source or "VOICE",
        part_name=claim.part.name if claim.part else None,
        part_number=claim.part.part_number if claim.part else claim.reported_part_number,
        supplier_name=claim.supplier.name if claim.supplier else None,
        batch_code=claim.batch_code,
        mechanic_name=claim.mechanic.full_name if claim.mechanic else None,
        repair_date=claim.repair_date,
        odometer_km=claim.odometer_km,
        failure_description=claim.failure_description,
        cause_category=claim.cause_category,
        repair_action=claim.repair_action,
        spoken_language=claim.spoken_language,
        extraction_confidence=claim.extraction_confidence,
        part_cost=claim.part_cost,
        labour_cost=claim.labour_cost,
        claim_amount=claim.claim_amount,
        exception_reasons=claim.exception_reasons or [],
        created_at=claim.created_at,
        filed_at=claim.filed_at,
        recovery=recovery_out(claim.recovery, claim.claim_number) if claim.recovery else None,
        stage=claim.stage,
        customer_name=claim.vehicle.customer_name,
        vin=claim.vehicle.vin,
        sale_date=claim.vehicle.sale_date,
        dealer_decided_by=claim.dealer_decided_by,
        dealer_decided_at=claim.dealer_decided_at,
        dealer_note=claim.dealer_note,
        oem_decided_by=claim.oem_decided_by,
        oem_decided_at=claim.oem_decided_at,
        oem_note=claim.oem_note,
        reimbursed_amount=claim.reimbursed_amount,
        reimbursed_at=claim.reimbursed_at,
        verdict=claim.verdict,
        verdict_reasons=claim.verdict_reasons or [],
        info_thread=claim.info_thread or [],
        part_evidence=claim.part_evidence or {},
    )
    dealer = claim.__dict__.get("dealership")
    if dealer is not None:
        data.update(dealership_code=dealer.code, dealership_name=f"{dealer.name}, {dealer.city}")
    if not supplier_view:
        data.update(supplier_name=None, batch_code=None, recovery=None)
    if mechanic_view:
        data.update(oem_decided_by=None, oem_decided_at=None, oem_note=None, reimbursed_amount=None, reimbursed_at=None,
                    dealer_note=None, dealership_code=None, dealership_name=None, status_label=MECHANIC_STATUS.get(claim.stage, claim.stage),
                    info_thread=[m for m in (claim.info_thread or []) if "mechanic" in (m.get("from"), m.get("to"))])
    job = claim.__dict__.get("job_card")
    if job is not None:
        data.update(job_number=job.job_number, complaint=job.complaint)
    if detail:
        snapshot = dict(claim.validation_snapshot or {})
        if not supplier_view:
            snapshot.pop("component", None)
            snapshot.pop("supplier", None)
        return WarrantyClaimDetailOut(**data, validation_snapshot=snapshot)
    return WarrantyClaimOut(**data)


def approval_out(approval: ApprovalRequest) -> ApprovalRequestOut:
    return ApprovalRequestOut(
        id=approval.id,
        request_type=approval.request_type,
        status=approval.status,
        priority=approval.priority,
        reasons=approval.reasons or [],
        summary=approval.summary,
        amount=approval.amount,
        claim_number=approval.claim.claim_number,
        claim_status=approval.claim.status,
        recovery_number=approval.recovery.recovery_number if approval.recovery else None,
        created_at=approval.created_at,
        decided_by=approval.decided_by,
        decision_notes=approval.decision_notes,
        decided_at=approval.decided_at,
    )
