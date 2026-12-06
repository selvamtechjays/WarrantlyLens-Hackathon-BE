"""Transactional data: warranty claims, supplier recoveries, approval requests."""

import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import JSON, Date, DateTime, Float, ForeignKey, Integer, Numeric, String, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin
from app.models.reference import Dealership, Mechanic, Part, Supplier, SupplierContract, Vehicle, VehicleComponent


class JobCard(TimestampMixin, Base):
    """Opened at the showroom when a customer reports a problem; the mechanic diagnoses it into a claim."""

    __tablename__ = "job_cards"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    job_number: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    vehicle_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("vehicles.id"), index=True)
    complaint: Mapped[str] = mapped_column(Text)
    odometer_km: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(16), default="OPEN", index=True)
    opened_by: Mapped[str] = mapped_column(String(200))
    voice_session_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    dealership_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("dealerships.id"), index=True)

    vehicle: Mapped[Vehicle] = relationship()


class WarrantyClaim(TimestampMixin, Base):
    __tablename__ = "warranty_claims"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    claim_number: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    voice_session_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("voice_sessions.id"), index=True)
    # VOICE = captured by the voice agent; DEALER = submitted through the dealer portal (often messy).
    source: Mapped[str] = mapped_column(String(16), default="VOICE", index=True)
    mechanic_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("mechanics.id"), index=True)
    vehicle_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("vehicles.id"), index=True)
    # Unknown on messy dealer claims until the recovery agent identifies the failed part.
    component_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("vehicle_components.id"), index=True)
    part_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("parts.id"), index=True)
    supplier_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("suppliers.id"), index=True)
    batch_code: Mapped[str | None] = mapped_column(String(64), index=True)
    reported_part_number: Mapped[str | None] = mapped_column(String(64))  # as written on the claim; may be wrong

    repair_date: Mapped[date] = mapped_column(Date)
    odometer_km: Mapped[int | None] = mapped_column(Integer)
    failure_description: Mapped[str] = mapped_column(Text)
    cause_category: Mapped[str | None] = mapped_column(String(32))
    repair_action: Mapped[str | None] = mapped_column(String(16))
    spoken_language: Mapped[str | None] = mapped_column(String(32))
    extraction_confidence: Mapped[float | None] = mapped_column(Float)

    part_cost: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    labour_cost: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    claim_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))

    status: Mapped[str] = mapped_column(String(32), index=True)
    exception_reasons: Mapped[list[str]] = mapped_column(JSON, default=list)
    validation_snapshot: Mapped[dict] = mapped_column(JSON, default=dict)
    filed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # Dealer -> manufacturer chain (status above keeps the adjudication result).
    stage: Mapped[str] = mapped_column(String(24), default="AWAITING_DEALER", index=True)
    job_card_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("job_cards.id"), index=True)
    dealer_decided_by: Mapped[str | None] = mapped_column(String(200))
    dealer_decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    dealer_note: Mapped[str | None] = mapped_column(Text)
    oem_decided_by: Mapped[str | None] = mapped_column(String(200))
    oem_decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    oem_note: Mapped[str | None] = mapped_column(Text)
    reimbursed_amount: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    reimbursed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    dealership_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("dealerships.id"), index=True)
    # Agent analysis of the mechanic report: WARRANTY (free), CUSTOMER_PAY, or NEED_INFO.
    verdict: Mapped[str | None] = mapped_column(String(16), index=True)
    verdict_reasons: Mapped[list[str]] = mapped_column(JSON, default=list)
    # "Need more info" conversation (manufacturer -> showroom -> mechanic and back).
    info_thread: Mapped[list[dict]] = mapped_column(JSON, default=list)
    part_evidence: Mapped[dict] = mapped_column(JSON, default=dict)  # the mechanic's answers to the supplier's part checks
    dealer_return_stage: Mapped[str | None] = mapped_column(String(24))  # where the showroom's answer goes back to
    mechanic_return_stage: Mapped[str | None] = mapped_column(String(24))  # where the mechanic's answer goes back to

    mechanic: Mapped[Mechanic | None] = relationship()
    vehicle: Mapped[Vehicle] = relationship()
    job_card: Mapped["JobCard | None"] = relationship()
    dealership: Mapped["Dealership | None"] = relationship()
    component: Mapped[VehicleComponent | None] = relationship()
    part: Mapped[Part | None] = relationship()
    supplier: Mapped[Supplier | None] = relationship()
    recovery: Mapped["SupplierRecovery | None"] = relationship(back_populates="claim", uselist=False)


class SupplierRecovery(TimestampMixin, Base):
    __tablename__ = "supplier_recoveries"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    recovery_number: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    claim_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("warranty_claims.id"), unique=True)
    supplier_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("suppliers.id"), index=True)
    contract_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("supplier_contracts.id"))
    part_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    labour_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    recoverable_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    status: Mapped[str] = mapped_column(String(32), index=True)
    submit_by: Mapped[date] = mapped_column(Date)
    supplier_reference: Mapped[str | None] = mapped_column(String(64))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The supplier's answer: accepted and paid (RECOVERED) or disputed, with a note / payment reference.
    supplier_note: Mapped[str | None] = mapped_column(Text)
    supplier_responded_by: Mapped[str | None] = mapped_column(String(200))
    supplier_responded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    payment_reference: Mapped[str | None] = mapped_column(String(64))

    claim: Mapped[WarrantyClaim] = relationship(back_populates="recovery")
    supplier: Mapped[Supplier] = relationship()
    contract: Mapped[SupplierContract] = relationship()


class ApprovalRequest(TimestampMixin, Base):
    __tablename__ = "approval_requests"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    request_type: Mapped[str] = mapped_column(String(48), index=True)
    status: Mapped[str] = mapped_column(String(16), index=True)
    claim_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("warranty_claims.id"), index=True)
    recovery_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("supplier_recoveries.id"))
    reasons: Mapped[list[str]] = mapped_column(JSON, default=list)
    summary: Mapped[str] = mapped_column(Text)
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    priority: Mapped[int] = mapped_column(Integer, default=2)  # 1 = high
    decided_by: Mapped[str | None] = mapped_column(String(200))
    decision_notes: Mapped[str | None] = mapped_column(Text)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    claim: Mapped[WarrantyClaim] = relationship()
    recovery: Mapped[SupplierRecovery | None] = relationship()


class RecoveryDecision(TimestampMixin, Base):
    """One run of the recovery agent on one claim: decision, reason, amount, step trace and human review."""

    __tablename__ = "recovery_decisions"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    claim_ref: Mapped[str] = mapped_column(String(32), index=True)  # as requested; may not exist
    claim_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("warranty_claims.id"), index=True)
    status: Mapped[str] = mapped_column(String(16), default="RUNNING", index=True)  # RUNNING / DONE / FAILED
    decision: Mapped[str | None] = mapped_column(String(16), index=True)  # RECOVER / NO_RECOVERY / NEEDS_INFO
    reason_code: Mapped[str | None] = mapped_column(String(40))
    part_number: Mapped[str | None] = mapped_column(String(64))
    supplier_name: Mapped[str | None] = mapped_column(String(200))
    amount: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    explanation: Mapped[str | None] = mapped_column(Text)
    grounding_errors: Mapped[list[str]] = mapped_column(JSON, default=list)
    steps: Mapped[list[dict]] = mapped_column(JSON, default=list)
    planner: Mapped[str] = mapped_column(String(64))  # Gemini model id, or "rules"
    model_calls: Mapped[int] = mapped_column(Integer, default=0)
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text)
    # Human in the loop: every decision is reviewed. Confirming RECOVER sends the recovery to the supplier.
    review_status: Mapped[str] = mapped_column(String(16), default="PENDING", index=True)
    reviewed_by: Mapped[str | None] = mapped_column(String(200))
    review_note: Mapped[str | None] = mapped_column(Text)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    recovery_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("supplier_recoveries.id"))

    claim: Mapped[WarrantyClaim | None] = relationship()
    recovery: Mapped[SupplierRecovery | None] = relationship()
