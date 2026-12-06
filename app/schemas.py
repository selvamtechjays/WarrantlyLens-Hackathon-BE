"""API request/response schemas."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.models.enums import ApprovalDecision


class ORMModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class SupplierRecoveryOut(ORMModel):
    id: uuid.UUID
    recovery_number: str
    claim_number: str | None = None
    supplier_name: str | None = None
    part_amount: Decimal
    labour_amount: Decimal
    recoverable_amount: Decimal
    status: str
    submit_by: date
    supplier_reference: str | None
    created_at: datetime
    decided_at: datetime | None
    supplier_note: str | None = None
    payment_reference: str | None = None


class WarrantyClaimOut(ORMModel):
    id: uuid.UUID
    claim_number: str
    status: str
    registration_number: str
    vehicle_model: str
    source: str = "VOICE"
    part_name: str | None
    part_number: str | None
    supplier_name: str | None
    batch_code: str | None
    mechanic_name: str | None
    repair_date: date
    odometer_km: int | None
    failure_description: str
    cause_category: str | None
    repair_action: str | None
    spoken_language: str | None
    extraction_confidence: float | None
    part_cost: Decimal
    labour_cost: Decimal
    claim_amount: Decimal
    exception_reasons: list[str]
    created_at: datetime
    filed_at: datetime | None
    recovery: SupplierRecoveryOut | None = None
    stage: str = "AWAITING_DEALER"
    job_number: str | None = None
    complaint: str | None = None
    customer_name: str | None = None
    vin: str | None = None
    sale_date: date | None = None
    dealer_decided_by: str | None = None
    dealer_decided_at: datetime | None = None
    dealer_note: str | None = None
    oem_decided_by: str | None = None
    oem_decided_at: datetime | None = None
    oem_note: str | None = None
    reimbursed_amount: Decimal | None = None
    reimbursed_at: datetime | None = None
    verdict: str | None = None
    verdict_reasons: list[str] = []
    info_thread: list[dict[str, Any]] = []
    dealership_code: str | None = None
    dealership_name: str | None = None
    part_evidence: dict[str, Any] = {}
    status_label: str | None = None


class WarrantyClaimDetailOut(WarrantyClaimOut):
    validation_snapshot: dict[str, Any]
    checks: list[dict[str, Any]] = []
    warranty_contract: dict[str, Any] | None = None


class ApprovalRequestOut(ORMModel):
    id: uuid.UUID
    request_type: str
    status: str
    priority: int
    reasons: list[str]
    summary: str
    amount: Decimal
    claim_number: str
    claim_status: str
    recovery_number: str | None
    created_at: datetime
    decided_by: str | None
    decision_notes: str | None
    decided_at: datetime | None


class ApprovalDecisionIn(BaseModel):
    decision: ApprovalDecision
    manager_name: str = Field(min_length=2, max_length=200)
    notes: str | None = Field(default=None, max_length=2000)


class ApprovalDecisionOut(BaseModel):
    approval: ApprovalRequestOut
    claim_status: str
    follow_up_recovery_number: str | None = None


class AgentSessionCreateIn(BaseModel):
    # Role comes from the signed-in user. Mechanic sessions may name a job card to diagnose.
    kind: str | None = Field(default=None, examples=["mechanic", "showroom"])
    mechanic_code: str | None = Field(default=None, examples=["M-101"])
    job_number: str | None = Field(default=None, examples=["J-3001"])


class ChainActionIn(BaseModel):
    # showroom: SUBMIT | CUSTOMER_PAY | ASK_MECHANIC | ANSWER;  manufacturer: APPROVE | REJECT | ASK_DEALER
    action: str = Field(examples=["SUBMIT"])
    note: str | None = Field(default=None, max_length=2000)
    recovery_planner: str | None = Field(default=None, description="manufacturer only: gemini | rules")


class AgentSessionOut(BaseModel):
    session_id: uuid.UUID
    mechanic_name: str
    channel: str
    role: str = "mechanic"
    job_card: dict[str, Any] | None = None
    draft: dict[str, Any]


class ToolInvocationOut(BaseModel):
    tool: str
    result: dict[str, Any]
    draft: dict[str, Any]
