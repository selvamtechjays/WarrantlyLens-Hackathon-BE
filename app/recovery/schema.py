"""The structured decision the recovery agent must return, and the stages it moves through."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, model_validator

REASONS: dict[str, set[str]] = {
    "RECOVER": {"COVERED_IN_WINDOW"},
    "NO_RECOVERY": {"OUTSIDE_WARRANTY_WINDOW", "NOT_SUPPLIER_FAULT", "DUPLICATE_CLAIM", "IN_HOUSE_PART"},
    "NEEDS_INFO": {"PART_NOT_IDENTIFIED", "NO_CONTRACT", "CLAIM_NOT_FOUND"},
}
REASON_CODES = sorted(set().union(*REASONS.values()))

REASON_TEXT = {
    "COVERED_IN_WINDOW": "Supplier part failed inside the contract warranty window",
    "OUTSIDE_WARRANTY_WINDOW": "Failure is outside the supplier contract warranty window",
    "NOT_SUPPLIER_FAULT": "Failure was caused by accident, misuse or neglect, not a part defect",
    "DUPLICATE_CLAIM": "The same repair was already recovered from the supplier",
    "IN_HOUSE_PART": "The part is made in-house; there is no supplier to recover from",
    "PART_NOT_IDENTIFIED": "The failed part could not be identified with certainty",
    "NO_CONTRACT": "No supplier contract is on file for this part",
    "CLAIM_NOT_FOUND": "The claim does not exist",
}

# Stage shown to people for each tool (the agent picks the order; these are the labels).
STAGES = {
    "get_claim": "Claim intake",
    "get_vehicle_history": "Vehicle history",
    "check_recovery_history": "Vehicle history",
    "find_supplier": "Find supplier",
    "check_supplier_contract": "Contract check",
    "submit_decision": "Decision",
}
STAGE_ORDER = ["Claim intake", "Vehicle history", "Find supplier", "Contract check", "Decision", "Human review"]


class Decision(BaseModel):
    claim_id: str
    decision: Literal["RECOVER", "NO_RECOVERY", "NEEDS_INFO"]
    reason_code: Literal[
        "COVERED_IN_WINDOW", "OUTSIDE_WARRANTY_WINDOW", "NOT_SUPPLIER_FAULT", "DUPLICATE_CLAIM",
        "IN_HOUSE_PART", "PART_NOT_IDENTIFIED", "NO_CONTRACT", "CLAIM_NOT_FOUND",
    ]
    part_number: str | None = Field(default=None, description="Failed part number, or null if not identified")
    supplier: str | None = Field(default=None, description="Supplier name exactly as returned by a tool, or null")
    amount: float | None = Field(default=None, description="amount_owed from check_supplier_contract; RECOVER only")
    explanation: str = Field(description="One or two sentences citing the tool results that decided it")

    @model_validator(mode="after")
    def _consistent(self) -> "Decision":
        if self.reason_code not in REASONS[self.decision]:
            raise ValueError(f"reason_code {self.reason_code} is not valid for decision {self.decision}")
        if (self.decision == "RECOVER") != (self.amount is not None):
            raise ValueError("amount must be set for RECOVER and null otherwise")
        if self.part_number in ("", "null", "None"):
            self.part_number = None
        if self.supplier in ("", "null", "None"):
            self.supplier = None
        return self
