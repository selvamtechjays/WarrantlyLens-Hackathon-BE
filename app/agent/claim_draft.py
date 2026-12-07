"""In-conversation claim draft and its lifecycle state machine.

    COLLECTING ──prepare_claim_readback──▶ AWAITING_CONFIRMATION ──submit_warranty_claim──▶ SUBMITTED
        ▲                                          │
        └────────── any field change / discard ────┘

Any change after the read-back invalidates it, so the mechanic always confirms exactly what is filed.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from dataclasses import asdict, dataclass, field
from enum import StrEnum


class DraftStatus(StrEnum):
    COLLECTING = "COLLECTING"
    AWAITING_CONFIRMATION = "AWAITING_CONFIRMATION"
    BLOCKED_DUPLICATE = "BLOCKED_DUPLICATE"
    SUBMITTED = "SUBMITTED"


CAPTURED_FIELDS = (
    "vehicle_identifier",
    "part_description",
    "odometer_km",
    "failure_description",
    "cause_category",
    "repair_action",
    "spoken_language",
    "extraction_confidence",
)

# Field -> clarifying question topic. These are mandatory before a read-back is allowed.
MANDATORY_FIELDS = {
    "vehicle": "vehicle registration number or VIN",
    "part": "which part was replaced or repaired",
    "odometer_km": "current odometer reading in km",
    "failure_description": "cause of failure",
    "cause_category": "failure category (wear, defect, electrical, accident, misuse)",
    "part_evidence": "the supplier's part checks",
}


@dataclass
class ClaimDraft:
    # Captured from speech (latest value wins, so mid-sentence corrections overwrite).
    vehicle_identifier: str | None = None
    part_description: str | None = None
    odometer_km: int | None = None
    failure_description: str | None = None
    cause_category: str | None = None
    repair_action: str = "REPLACED"
    spoken_language: str | None = None
    extraction_confidence: float | None = None

    # Resolved from the database by the tool layer (never produced by the model).
    vehicle_id: str | None = None
    registration_number: str | None = None
    vehicle_model: str | None = None
    vehicle_match_quality: str | None = None
    component_id: str | None = None
    part_id: str | None = None
    part_name: str | None = None
    part_number: str | None = None
    part_category: str | None = None
    supplier_name: str | None = None
    batch_code: str | None = None
    serial_number: str | None = None
    # What the supplier contract needs the mechanic to report for this part, and the answers so far.
    evidence_required: list[dict] = field(default_factory=list)
    part_evidence: dict = field(default_factory=dict)

    # Lifecycle.
    status: DraftStatus = DraftStatus.COLLECTING
    readback_token: str | None = None
    readback_fingerprint: str | None = None
    mechanic_turns: int = 0
    mechanic_turns_at_readback: int | None = None
    evidence_turn: int | None = None  # mechanic turn in which supplier checks were last filled
    ui_confirmed: bool = False
    duplicate_override: bool = False
    claim_number: str | None = None
    job_number: str | None = None  # job card being diagnosed, when the session started from one
    info_requests: list[dict] = field(default_factory=list)  # showroom questions waiting for this mechanic
    info_answer: dict | None = None  # answer being read back / sent
    corrections: list[dict] = field(default_factory=list)

    # ------------------------------------------------------------------ helpers

    def missing_fields(self) -> list[str]:
        missing = []
        if not self.vehicle_id:
            missing.append("vehicle")
        if not self.component_id:
            missing.append("part")
        if self.odometer_km is None:
            missing.append("odometer_km")
        if not self.failure_description:
            missing.append("failure_description")
        if not self.cause_category:
            missing.append("cause_category")
        if self.evidence_missing():
            missing.append("part_evidence")
        return missing

    def evidence_missing(self) -> list[dict]:
        return [i for i in self.evidence_required if not str(self.part_evidence.get(i["key"]) or "").strip()]

    def missing_field_prompts(self) -> list[str]:
        out = []
        for f in self.missing_fields():
            if f == "part_evidence":
                out += [f"{i['label']} (key {i['key']}): {i['question']}" for i in self.evidence_missing()]
            else:
                out.append(MANDATORY_FIELDS[f])
        return out

    def fingerprint(self) -> str:
        material = {
            k: getattr(self, k)
            for k in ("vehicle_id", "component_id", "odometer_km", "failure_description", "cause_category", "repair_action", "part_evidence")
        }
        return hashlib.sha256(json.dumps(material, sort_keys=True, default=str).encode()).hexdigest()

    def invalidate_readback(self) -> bool:
        """Return True when an existing read-back was invalidated."""
        had_readback = self.status in (DraftStatus.AWAITING_CONFIRMATION, DraftStatus.BLOCKED_DUPLICATE)
        self.status = DraftStatus.COLLECTING
        self.readback_token = None
        self.readback_fingerprint = None
        self.mechanic_turns_at_readback = None
        self.ui_confirmed = False
        self.duplicate_override = False
        return had_readback

    def open_readback(self, duplicate_override: bool = False) -> str:
        self.status = DraftStatus.AWAITING_CONFIRMATION
        self.duplicate_override = duplicate_override
        self.readback_token = secrets.token_hex(4)
        self.readback_fingerprint = self.fingerprint()
        self.mechanic_turns_at_readback = self.mechanic_turns
        self.ui_confirmed = False
        return self.readback_token

    def mechanic_responded_since_readback(self) -> bool:
        if self.ui_confirmed:
            return True
        return self.mechanic_turns_at_readback is not None and self.mechanic_turns > self.mechanic_turns_at_readback

    def clear_resolution(self, scope: str) -> None:
        if scope in ("vehicle", "all"):
            for name in ("vehicle_id", "registration_number", "vehicle_model", "vehicle_match_quality"):
                setattr(self, name, None)
        if scope in ("vehicle", "part", "all"):
            for name in ("component_id", "part_id", "part_name", "part_number", "part_category", "supplier_name", "batch_code", "serial_number"):
                setattr(self, name, None)
            self.evidence_required = []

    def to_public_dict(self) -> dict:
        data = asdict(self)
        data["status"] = self.status.value
        data["missing_fields"] = self.missing_fields()
        data["evidence_missing"] = [i["key"] for i in self.evidence_missing()]
        data.pop("readback_fingerprint", None)
        return data
