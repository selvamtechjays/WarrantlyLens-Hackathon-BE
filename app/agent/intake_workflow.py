"""Warranty Claim Intake Workflow.

The stateful orchestrator behind one mechanic conversation. Gemini decides *what to ask*;
this workflow decides *what is true*: it resolves vehicles and parts from build records, runs
every rule in code, guards the read-back/confirmation gate and files the claim.

Each public coroutine backs exactly one agent tool (see ``app.agent.tools``).
"""

from __future__ import annotations

import logging
import secrets
import uuid
from collections.abc import Awaitable, Callable
from datetime import date
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.claim_draft import CAPTURED_FIELDS, MANDATORY_FIELDS, ClaimDraft, DraftStatus
from app.core.config import get_settings
from app.db.base import utcnow
from app.db.session import session_factory
from app.domain import part_evidence, rules
from app.models import VoiceSession
from app.models.enums import CauseCategory, EventActor, EventType, ExceptionReason, RepairAction, VoiceSessionStatus
from app.services import vehicle_registry
from app.services.audit_trail import record_event
from app.services.claim_adjudication import AdjudicationInput, AdjudicationResult, adjudicate
from app.services.claim_filing import ClaimDetails, file_claim
from app.services.claim_voiding import VoidError, void_claim

logger = logging.getLogger(__name__)

DraftListener = Callable[[ClaimDraft], Awaitable[None]]


def _speakable_amount(amount: Any) -> str:
    return f"Rs {rules.money(amount):,.0f}" if rules.money(amount) == rules.money(amount).to_integral() else f"Rs {rules.money(amount):,.2f}"


class WarrantyClaimIntakeWorkflow:
    def __init__(self, *, voice_session_id: uuid.UUID, mechanic_id: uuid.UUID, repair_date: date | None = None) -> None:
        self.voice_session_id = voice_session_id
        self.mechanic_id = mechanic_id
        self.repair_date = repair_date or date.today()
        self.draft = ClaimDraft()
        self._listeners: list[DraftListener] = []
        self.last_filed_claim: str | None = None  # survives draft resets so 'cancel that claim' still works
        self.recovery_planner: str | None = None  # None = configured planner (Gemini); 'rules' = no AI cost
        self._void_request: tuple[str, int] | None = None  # (claim_number, mechanic turns when asked)
        self.job_card: dict | None = None  # job card opened at the showroom that this session diagnoses
        self._info_pending: dict | None = None  # answer to a showroom question, read back and waiting for a yes

    async def attach_job_card(self, job_card: dict) -> None:
        """Pre-fill the draft from the showroom job card: the mechanic only has to say what failed and why."""
        self.job_card = job_card
        self.draft.job_number = job_card["job_number"]
        fields = {"vehicle_identifier": job_card["registration_number"]}
        if job_card.get("odometer_km"):
            fields["odometer_km"] = job_card["odometer_km"]
        await self.capture_claim_details(**fields)

    def has_output(self) -> bool:
        return bool(self.draft.claim_number or self.last_filed_claim or (self.draft.info_answer or {}).get("sent"))

    # ------------------------------------------------------------------ plumbing

    def add_listener(self, listener: DraftListener) -> None:
        self._listeners.append(listener)

    async def _notify(self) -> None:
        await self.persist_snapshot()
        for listener in self._listeners:
            try:
                await listener(self.draft)
            except Exception:
                logger.exception("Draft listener failed")

    async def persist_snapshot(self, **updates: Any) -> None:
        async with session_factory()() as db:
            session = await db.get(VoiceSession, self.voice_session_id)
            if session is None:
                return
            session.draft_snapshot = self.draft.to_public_dict()
            for key, value in updates.items():
                setattr(session, key, value)
            await db.commit()

    async def _event(self, event_type: EventType, message: str, actor: EventActor = EventActor.AGENT, **kw: Any) -> None:
        await record_event(event_type, actor, message, voice_session_id=self.voice_session_id, **kw)

    def register_mechanic_turn(self) -> None:
        """Called by the voice gateway whenever the mechanic finishes speaking."""
        self.draft.mechanic_turns += 1

    async def register_ui_confirmation(self) -> dict:
        """Mechanic tapped 'Confirm' on the device: equivalent to a spoken yes on the open read-back."""
        p = getattr(self, "_info_pending", None)
        if p is not None:
            p["turns"] = -1  # the press answers the answer's read-back
            await self._event(EventType.MECHANIC_CONFIRMED, "Mechanic confirmed the answer on screen", EventActor.MECHANIC)
            return {"accepted": True}
        if self.draft.status != DraftStatus.AWAITING_CONFIRMATION:
            return {"accepted": False, "reason": "No read-back is awaiting confirmation"}
        self.draft.ui_confirmed = True
        await self._event(EventType.MECHANIC_CONFIRMED, "Mechanic confirmed the read-back on device", EventActor.MECHANIC)
        await self._notify()
        return {"accepted": True}

    def submit_on_screen(self) -> tuple[str, dict] | None:
        """The mechanic pressed Submit under the read-back: same gate as a spoken yes (token, fingerprint, rules)."""
        p = getattr(self, "_info_pending", None)
        if p is not None:
            p["turns"] = -1  # the press is the mechanic's answer to the read-back
            return "send_info_answer", {"readback_token": p["token"], "confirmed": True}
        if self.draft.status != DraftStatus.AWAITING_CONFIRMATION:
            return None
        self.draft.ui_confirmed = True
        return "submit_warranty_claim", {"readback_token": self.draft.readback_token, "mechanic_confirmed": True}

    def _draft_state(self) -> dict:
        return {
            "status": self.draft.status.value,
            "missing_fields": self.draft.missing_fields(),
            "ask_mechanic_for": self.draft.missing_field_prompts(),
        }

    # ------------------------------------------------------------------ resolution

    async def _resolve_vehicle(self, db: AsyncSession, issues: list[str]) -> None:
        d = self.draft
        d.clear_resolution("vehicle")
        match = await vehicle_registry.find_vehicle(db, d.vehicle_identifier or "")
        if match.vehicle is None:
            if match.match_quality == "ambiguous":
                regs = ", ".join(v.registration_number or v.vin for v in match.candidates[:5])
                issues.append(f"Vehicle identifier is ambiguous; matching registrations: {regs}. Ask which one.")
            else:
                issues.append("No vehicle found for that registration/VIN. Ask the mechanic to repeat it clearly.")
            return
        v = match.vehicle
        if v.sale_date is None:
            issues.append("That vehicle is unsold dealer stock with no customer warranty; the showroom must record the sale first.")
            return
        d.vehicle_id, d.registration_number, d.vehicle_model = str(v.id), v.registration_number, v.model
        d.vehicle_match_quality = match.match_quality
        if match.match_quality == "partial":
            issues.append(f"Vehicle matched on partial number as {v.registration_number} ({v.model}); confirm with the mechanic.")

    async def _resolve_component(self, db: AsyncSession, issues: list[str]) -> None:
        d = self.draft
        d.clear_resolution("part")
        if not d.vehicle_id or not d.part_description:
            return
        vehicle = await vehicle_registry.get_vehicle(db, uuid.UUID(d.vehicle_id))
        if vehicle is None:
            return
        match = vehicle_registry.match_component(vehicle.components, d.part_description)
        if match.component is None:
            if match.candidates:
                names = ", ".join(sorted({c.part.name for c in match.candidates}))
                issues.append(f"Part description is ambiguous; this vehicle has: {names}. Ask which one.")
            else:
                names = ", ".join(sorted(c.part.name for c in vehicle.components))
                issues.append(f"'{d.part_description}' is not in this vehicle's build record ({names}). Ask again.")
            return
        c = match.component
        d.component_id, d.part_id = str(c.id), str(c.part_id)
        d.part_name, d.part_number, d.part_category = c.part.name, c.part.part_number, c.part.category
        d.supplier_name, d.batch_code, d.serial_number = c.supplier.name, c.batch_code, c.serial_number
        # The supplier's part checks come from its contract for this part (category default if none on file).
        contract = await vehicle_registry.find_supplier_contract(db, c.supplier_id, c.part.category, c.fitted_on)
        d.evidence_required = list(contract.evidence_required or []) if contract and contract.evidence_required \
            else part_evidence.for_category(c.part.category)
        keep = {i["key"] for i in d.evidence_required}
        d.part_evidence = {k: v for k, v in d.part_evidence.items() if k in keep}

    # ------------------------------------------------------------------ tools

    async def capture_claim_details(self, **fields: Any) -> dict:
        d = self.draft
        if d.status == DraftStatus.SUBMITTED:
            return {"error": "This claim was already submitted. Call discard_claim_draft to start a new claim."}

        changes: list[dict] = []
        issues: list[str] = []
        evidence_in = fields.pop("part_evidence", None) or []
        for name in CAPTURED_FIELDS:
            if name not in fields or fields[name] in (None, ""):
                continue
            value = fields[name]
            if name == "odometer_km":
                try:
                    value = int(round(float(str(value).replace(",", ""))))
                except ValueError:
                    issues.append("Odometer reading was not a number; ask again.")
                    continue
            elif name == "cause_category":
                value = str(value).upper()
                if value not in CauseCategory.__members__:
                    value = CauseCategory.OTHER.value
            elif name == "repair_action":
                value = str(value).upper()
                if value not in RepairAction.__members__:
                    value = RepairAction.REPLACED.value
            elif name == "extraction_confidence":
                value = max(0.0, min(1.0, float(value)))
            else:
                value = str(value).strip()
            old = getattr(d, name)
            if old == value:
                continue
            setattr(d, name, value)
            changes.append({"field": name, "previous": old, "value": value, "is_correction": old is not None})

        async with session_factory()() as db:
            changed = {c["field"] for c in changes}
            if "vehicle_identifier" in changed:
                await self._resolve_vehicle(db, issues)
            if changed & {"vehicle_identifier", "part_description"}:
                await self._resolve_component(db, issues)
            # Answers to the supplier's part checks (after the part is resolved, so keys can be matched).
            answers: list[tuple[str, str]] = []
            for item in evidence_in if isinstance(evidence_in, list) else []:
                if not isinstance(item, dict):
                    continue
                key = part_evidence.normalise_key(str(item.get("item") or item.get("key") or ""), d.evidence_required)
                value = str(item.get("value") or "").strip()
                if key and value and d.part_evidence.get(key) != value:
                    answers.append((key, value))
            if answers and d.evidence_turn is not None and d.evidence_turn == d.mechanic_turns:
                # Checks were already filled from this utterance: these answers did not come from the mechanic.
                labels = ", ".join(e["label"] for e in d.evidence_required if e["key"] in {k for k, _ in answers})
                issues.append(f"Not saved: the mechanic has not answered {labels} yet. Ask ONE check, then wait for "
                              "their answer. Never fill a supplier check yourself.")
                answers = []
            for key, value in answers:
                old = d.part_evidence.get(key)
                d.part_evidence = {**d.part_evidence, key: value}
                changes.append({"field": f"evidence.{key}", "previous": old, "value": value, "is_correction": old is not None})
            if answers:
                d.evidence_turn = d.mechanic_turns
            if d.vehicle_id and d.odometer_km is not None and "odometer_km" in changed:
                vehicle = await vehicle_registry.get_vehicle(db, uuid.UUID(d.vehicle_id))
                if vehicle:
                    issue = rules.assess_odometer(
                        vehicle.last_recorded_odometer_km, d.odometer_km, get_settings().max_plausible_odometer_jump_km
                    )
                    if issue:
                        issues.append(issue + ". Ask the mechanic to re-check the odometer.")

        if not changes and not issues:
            return {"changes": [], "draft": self._draft_state(), "note": "No new information captured."}

        tracked = {"vehicle_identifier", "part_description", "odometer_km", "failure_description", "cause_category", "repair_action"}
        invalidated = False
        if any(c["field"] in tracked or c["field"].startswith("evidence.") for c in changes):
            invalidated = d.invalidate_readback()

        for change in changes:
            if change["is_correction"] and change["field"] in tracked:
                d.corrections.append({"field": change["field"], "from": change["previous"], "to": change["value"]})
                await self._event(
                    EventType.FIELD_CORRECTED,
                    f"Correction captured: {change['field']} {change['previous']} -> {change['value']}",
                    EventActor.MECHANIC,
                    payload=change,
                )
            elif change["field"] in tracked:
                await self._event(
                    EventType.FIELD_CAPTURED, f"Captured {change['field']} = {change['value']}", payload=change
                )
        if issues or d.missing_fields():
            await self._event(
                EventType.CLARIFICATION_REQUIRED,
                "Clarification needed: " + "; ".join(issues or d.missing_field_prompts()),
                payload={"issues": issues, "missing": d.missing_fields()},
            )
        await self._notify()

        response = {
            "changes": changes,
            "issues": issues,
            "readback_invalidated": invalidated,
            "resolved": {
                "vehicle": f"{d.registration_number} {d.vehicle_model}" if d.vehicle_id else None,
                "part": d.part_name,
                "supplier": d.supplier_name,
                "batch": d.batch_code,
            },
            "part_checks": {"required": d.evidence_required, "answered": d.part_evidence,
                            "missing": [i["key"] for i in d.evidence_missing()]},
            "draft": self._draft_state(),
        }
        if issues:
            response["next_step"] = "Resolve the issues with one short question."
        elif d.missing_fields():
            ask = [MANDATORY_FIELDS[f] for f in d.missing_fields() if f not in ("cause_category", "part_evidence")]
            gaps = d.evidence_missing()
            if not ask and gaps:
                response["next_step"] = ("The supplier needs these part checks before the report can be submitted. Ask ONE at a time, "
                                         f"starting with: {gaps[0]['question']} Then call capture_claim_details with "
                                         "part_evidence=[{item: key, value: answer}]. Remaining: "
                                         + ", ".join(f"{g['key']} ({g['label']})" for g in gaps))
            elif not ask:
                response["next_step"] = ("Do not ask the mechanic. Infer cause_category yourself from failure_description "
                                         "and call capture_claim_details with it now.")
            else:
                response["next_step"] = "Ask for: " + ", ".join(ask) + (
                    ". Infer cause_category yourself; never ask for it." if "cause_category" in d.missing_fields() else "")
        else:
            # Latency: adjudicate and open the read-back in this same tool call, so the agent can speak after
            # ONE model round trip instead of two. Safety is unchanged: submission still requires a mechanic
            # turn after the read-back and the read-back token.
            readback = await self.prepare_claim_readback()
            response["readback"] = readback
            response["next_step"] = readback.get("next_step") or "Read back the details and wait for an explicit yes."
        return response

    async def lookup_vehicle_build_record(self, vehicle_identifier: str | None = None, part_description: str | None = None) -> dict:
        identifier = vehicle_identifier or self.draft.vehicle_identifier
        if not identifier:
            return {"found": False, "error": "No vehicle identifier yet. Ask the mechanic for the registration number."}
        async with session_factory()() as db:
            match = await vehicle_registry.find_vehicle(db, identifier)
            if match.vehicle is None:
                return {
                    "found": False,
                    "match_quality": match.match_quality,
                    "candidates": [v.registration_number or v.vin for v in match.candidates[:5]],
                }
            v = match.vehicle
            components = v.components
            matched = None
            description = part_description or self.draft.part_description
            if description:
                cm = vehicle_registry.match_component(components, description)
                matched = cm.component
            policy = vehicle_registry.active_policy(v)
            return {
                "found": True,
                "match_quality": match.match_quality,
                "vehicle": {
                    "registration_number": v.registration_number,
                    "vin": v.vin,
                    "model": v.model,
                    "variant": v.variant,
                    "build_date": v.build_date.isoformat(),
                    "sale_date": v.sale_date.isoformat() if v.sale_date else None,
                    "last_recorded_odometer_km": v.last_recorded_odometer_km,
                    "warranty_plan": policy.plan_name if policy else None,
                },
                "matched_component": self._component_dict(matched) if matched else None,
                "build_record": [self._component_dict(c) for c in components] if not matched else None,
            }

    @staticmethod
    def _component_dict(c: Any) -> dict:
        return {
            "part_name": c.part.name,
            "part_number": c.part.part_number,
            "category": c.part.category,
            "supplier": c.supplier.name,
            "supplier_code": c.supplier.code,
            "batch_code": c.batch_code,
            "serial_number": c.serial_number,
            "fitted_on": c.fitted_on.isoformat(),
        }

    def _require(self, *names: str) -> str | None:
        missing = [n for n in names if n in self.draft.missing_fields()]
        if missing:
            return "Missing: " + ", ".join(missing) + ". Ask the mechanic for it first."
        return None

    async def _adjudicate(self, db: AsyncSession, cause_category: str | None = None) -> AdjudicationResult:
        d = self.draft
        return await adjudicate(
            db,
            AdjudicationInput(
                vehicle_id=uuid.UUID(d.vehicle_id),
                component_id=uuid.UUID(d.component_id),
                odometer_km=d.odometer_km,
                cause_category=cause_category or d.cause_category or CauseCategory.OTHER.value,
                extraction_confidence=d.extraction_confidence,
                repair_date=self.repair_date,
            ),
        )

    async def verify_customer_warranty(self) -> dict:
        if err := self._require("vehicle", "part", "odometer_km"):
            return {"error": err}
        async with session_factory()() as db:
            result = await self._adjudicate(db)
        return {"repair_date": self.repair_date.isoformat(), **result.warranty.to_dict()}

    async def detect_duplicate_claim(self) -> dict:
        if err := self._require("vehicle", "part"):
            return {"error": err}
        d = self.draft
        async with session_factory()() as db:
            duplicates = await vehicle_registry.find_duplicate_claims(
                db,
                vehicle_id=uuid.UUID(d.vehicle_id),
                part_id=uuid.UUID(d.part_id),
                repair_date=self.repair_date,
                window_days=get_settings().duplicate_window_days,
            )
        if duplicates:
            await self._event(
                EventType.CLARIFICATION_REQUIRED,
                f"Duplicate detected: existing claim {duplicates[0].claim_number} for {d.part_name} on {d.registration_number}",
                payload={"duplicates": [c.claim_number for c in duplicates]},
            )
        return {
            "is_duplicate": bool(duplicates),
            "window_days": get_settings().duplicate_window_days,
            "existing_claims": [
                {"claim_number": c.claim_number, "status": c.status, "repair_date": c.repair_date.isoformat(), "odometer_km": c.odometer_km}
                for c in duplicates
            ],
        }

    async def evaluate_supplier_recovery(self) -> dict:
        if err := self._require("vehicle", "part", "odometer_km"):
            return {"error": err}
        async with session_factory()() as db:
            result = await self._adjudicate(db)
        return {
            "supplier": self.draft.supplier_name,
            "batch_code": self.draft.batch_code,
            "cause_category_used": self.draft.cause_category or CauseCategory.OTHER.value,
            **result.recovery.to_dict(),
            "note": "Any recovery is created only after the claim is filed and always needs manager approval.",
        }

    async def prepare_claim_readback(self, request_manager_override: bool = False) -> dict:
        d = self.draft
        if d.status == DraftStatus.SUBMITTED:
            return {"error": f"Claim {d.claim_number} is already submitted."}
        if d.missing_fields():
            await self._event(
                EventType.SUBMISSION_BLOCKED,
                "Read-back refused: mandatory fields missing",
                payload={"missing": d.missing_fields()},
            )
            return {"ready": False, "missing_fields": d.missing_fields(), "ask_mechanic_for": d.missing_field_prompts()}

        async with session_factory()() as db:
            result = await self._adjudicate(db)

        exceptions = result.exception_reasons
        if ExceptionReason.DUPLICATE_CLAIM in exceptions and not request_manager_override:
            d.invalidate_readback()
            d.status = DraftStatus.BLOCKED_DUPLICATE
            existing = result.duplicates[0]
            await self._event(
                EventType.SUBMISSION_BLOCKED,
                f"Duplicate blocked: {d.part_name} on {d.registration_number} already claimed in {existing.claim_number}",
                payload={"existing_claim": existing.claim_number},
            )
            await self._notify()
            return {
                "ready": False,
                "blocked": True,
                "reason": "DUPLICATE_CLAIM",
                "existing_claim": {
                    "claim_number": existing.claim_number,
                    "status": existing.status,
                    "repair_date": existing.repair_date.isoformat(),
                },
                "next_step": (
                    "Tell the mechanic this is a duplicate of the existing claim and that no new claim will be filed. "
                    "Only if the mechanic insists this is a genuine repeat failure, call prepare_claim_readback with "
                    "request_manager_override=true; the claim is then held for manager review, never auto-filed."
                ),
            }

        token = d.open_readback(duplicate_override=request_manager_override)
        recovery = result.recovery
        facts = {
            "vehicle": f"{result.vehicle.registration_number} ({result.vehicle.model})",
            "part": result.part.name,
            "part_number": result.part.part_number,
            "supplier": result.component.supplier.name,
            "batch_code": result.component.batch_code,
            "odometer_km": d.odometer_km,
            "cause": d.failure_description,
            "cause_category": d.cause_category,
            "repair_action": d.repair_action,
            "claim_amount": str(result.costs.total),
            "route": result.route,
            "verdict": rules.warranty_verdict(exceptions)[0],
            "part_checks": part_evidence.labelled(d.evidence_required, d.part_evidence),
            "exception_reasons": [rules.EXCEPTION_DESCRIPTIONS[r] for r in exceptions],
            "recoverable_amount": str(recovery.recoverable_amount) if recovery.eligible else None,
        }
        script = (
            f"{result.part.name} {d.repair_action.lower()}, vehicle {result.vehicle.registration_number}, "
            f"{d.odometer_km:,} km, cause: {d.failure_description}. "
        )
        if d.part_evidence:
            script += "Checks: " + "; ".join(f"{e['label']} {e['value']}" for e in part_evidence.labelled(d.evidence_required, d.part_evidence)
                                             if e["value"]) + ". "
        if facts["verdict"] == "CUSTOMER_PAY":
            script += "Not covered by the warranty: " + "; ".join(facts["exception_reasons"]) + ". The showroom will treat it as a paid repair. "
        elif exceptions:
            script += "The showroom will check this: " + "; ".join(facts["exception_reasons"]) + ". "
        script += "Is that correct?"
        await self._event(EventType.READBACK_PREPARED, f"Read-back prepared: {script}", payload=facts)
        await self._notify()
        return {
            "ready": True,
            "readback_token": token,
            "readback_script": script,
            "facts": facts,
            "next_step": (
                "Read the script back to the mechanic in their language and wait for an explicit yes. "
                "On yes call submit_warranty_claim with this readback_token. On any correction call capture_claim_details."
            ),
        }

    async def submit_warranty_claim(self, readback_token: str, mechanic_confirmed: bool) -> dict:
        d = self.draft
        blocked = None
        if d.status == DraftStatus.SUBMITTED:
            blocked = f"Claim {d.claim_number} is already submitted."
        elif d.status == DraftStatus.BLOCKED_DUPLICATE:
            blocked = "Duplicate claim: submission is blocked. Nothing was filed."
        elif d.status != DraftStatus.AWAITING_CONFIRMATION:
            blocked = "No confirmed read-back. Call prepare_claim_readback and read it to the mechanic first."
        elif readback_token != d.readback_token:
            blocked = "Read-back token does not match the latest read-back. Read the claim back again."
        elif d.fingerprint() != d.readback_fingerprint:
            blocked = "Claim details changed after the read-back. Read the claim back again."
        elif not mechanic_confirmed:
            blocked = "Mechanic has not confirmed. Ask them to confirm or correct."
        elif not d.mechanic_responded_since_readback():
            blocked = "The mechanic has not responded since the read-back. Wait for their spoken confirmation."
        if blocked:
            await self._event(EventType.SUBMISSION_BLOCKED, f"Submission blocked: {blocked}")
            return {"filed": False, "error": blocked}

        await self._event(EventType.MECHANIC_CONFIRMED, "Mechanic confirmed the read-back", EventActor.MECHANIC)

        async with session_factory()() as db:
            result = await self._adjudicate(db)
            if ExceptionReason.DUPLICATE_CLAIM in result.exception_reasons and not d.duplicate_override:
                d.status = DraftStatus.BLOCKED_DUPLICATE
                await self._event(EventType.SUBMISSION_BLOCKED, "Duplicate detected at submission; not filed")
                await self._notify()
                return {"filed": False, "error": "Duplicate claim detected; nothing was filed.", "existing_claims": [c.claim_number for c in result.duplicates]}
            outcome = await file_claim(
                db,
                result,
                ClaimDetails(
                    mechanic_id=self.mechanic_id,
                    voice_session_id=self.voice_session_id,
                    repair_date=self.repair_date,
                    odometer_km=d.odometer_km,
                    failure_description=d.failure_description,
                    cause_category=d.cause_category,
                    repair_action=d.repair_action,
                    spoken_language=d.spoken_language,
                    extraction_confidence=d.extraction_confidence,
                    job_card_id=uuid.UUID(self.job_card["job_card_id"]) if self.job_card else None,
                    dealership_id=uuid.UUID(self.job_card["dealership_id"])
                    if self.job_card and self.job_card.get("dealership_id") else None,
                    part_evidence=dict(d.part_evidence),
                ),
            )

        claim = outcome.claim
        d.status = DraftStatus.SUBMITTED
        d.claim_number = claim.claim_number
        self.last_filed_claim = claim.claim_number
        await self.persist_snapshot(claim_id=claim.id)

        if outcome.review_request:
            await self._event(
                EventType.CLAIM_ESCALATED,
                f"Claim {claim.claim_number} held for manager review: {', '.join(claim.exception_reasons)}",
                claim_id=claim.id,
                payload=outcome.to_dict(),
            )
        else:
            await self._event(
                EventType.CLAIM_FILED,
                f"Claim {claim.claim_number} filed for {_speakable_amount(claim.claim_amount)}",
                claim_id=claim.id,
                payload=outcome.to_dict(),
            )
        if outcome.recovery:
            await self._event(
                EventType.RECOVERY_INITIATED,
                f"Recovery {outcome.recovery.recovery_number} of {_speakable_amount(outcome.recovery.recoverable_amount)} "
                f"from {d.supplier_name} sent for manager approval",
                EventActor.SYSTEM,
                claim_id=claim.id,
            )
        await self._notify()

        self.job_card = None
        if outcome.review_request:
            say = (f"Claim {claim.claim_number} is recorded with exceptions and sent to the showroom service manager, "
                   "who will review them before it goes to the manufacturer.")
        else:
            say = (f"Claim {claim.claim_number} is recorded and sent to the showroom service manager for approval. "
                   "After approval it goes to the manufacturer.")
        return {"filed": True, **outcome.to_dict(), "stage": claim.stage, "next_owner": "showroom service manager",
                "confirmation_script": say}

    async def void_filed_claim(self, reason: str, mechanic_confirmed: bool = False, claim_number: str | None = None) -> dict:
        """Undo: two steps. First call asks the mechanic to confirm; the void happens only on a later call after
        the mechanic has spoken (same gate as submission)."""
        target = (claim_number or self.last_filed_claim or "").strip().upper()
        if not target:
            return {"voided": False, "error": "No claim has been filed in this session, so there is nothing to undo."}
        pending = self._void_request
        if pending is None or pending[0] != target or not mechanic_confirmed:
            self._void_request = (target, self.draft.mechanic_turns)
            await self._event(EventType.CLAIM_VOID_REQUESTED, f"Mechanic asked to cancel claim {target}: {reason}", EventActor.MECHANIC)
            return {
                "voided": False,
                "confirmation_required": True,
                "readback_script": f"Cancel claim {target}? It will be withdrawn along with any supplier recovery. Please say yes to confirm.",
                "next_step": "Read the script and wait. Only after an explicit yes, call void_filed_claim again with mechanic_confirmed=true.",
            }
        if self.draft.mechanic_turns <= pending[1]:
            return {"voided": False, "error": "The mechanic has not answered yet. Wait for their spoken yes."}
        self._void_request = None
        try:
            async with session_factory()() as db:
                outcome = await void_claim(db, target, reason=reason, actor=EventActor.MECHANIC,
                                           mechanic_id=self.mechanic_id, voice_session_id=self.voice_session_id)
        except VoidError as exc:
            return {"voided": False, "error": str(exc)}
        if self.draft.claim_number == target:
            turns = self.draft.mechanic_turns
            self.draft = ClaimDraft(mechanic_turns=turns)
        if self.last_filed_claim == target:
            self.last_filed_claim = None
        await self._notify()
        say = f"Claim {target} cancelled."
        if outcome.recovery_cancelled:
            say += " The supplier recovery was also withdrawn."
        say += " You can give me the correct details now."
        return {"voided": True, **outcome.to_dict(), "confirmation_script": say}

    # ------------------------------------------------------------------ questions from the showroom

    async def list_info_requests(self) -> dict:
        from sqlalchemy import select

        from app.models import WarrantyClaim
        from app.models.enums import ClaimStage

        async with session_factory()() as db:
            claims = (await db.execute(select(WarrantyClaim).where(
                WarrantyClaim.mechanic_id == self.mechanic_id, WarrantyClaim.stage == ClaimStage.INFO_FROM_MECHANIC.value)
            )).scalars().all()
            items = [{"claim_number": c.claim_number,
                      "question": next((m["text"] for m in reversed(c.info_thread or []) if m.get("to") == "mechanic"), ""),
                      "failure": c.failure_description} for c in claims]
        self.draft.info_requests = items
        await self._notify()
        return {"count": len(items), "requests": items,
                "next_step": "Read the question and ask the mechanic for the answer." if items else "No questions are waiting."}

    async def prepare_info_answer(self, claim_number: str, answer: str) -> dict:
        from sqlalchemy import select

        from app.models import WarrantyClaim
        from app.models.enums import ClaimStage

        text = (answer or "").strip()
        if not text:
            return {"ready": False, "error": "Ask the mechanic for the answer."}
        async with session_factory()() as db:
            claim = (await db.execute(select(WarrantyClaim).where(
                WarrantyClaim.claim_number == (claim_number or "").strip().upper(), WarrantyClaim.mechanic_id == self.mechanic_id)
            )).scalar_one_or_none()
        if claim is None or claim.stage != ClaimStage.INFO_FROM_MECHANIC.value:
            return {"ready": False, "error": "No question is waiting for you on that claim. Call list_info_requests."}
        token = secrets.token_hex(4)
        self._info_pending = {"claim_number": claim.claim_number, "answer": text, "token": token, "turns": self.draft.mechanic_turns}
        script = f"Answer to the showroom on {claim.claim_number}: {text}. Send it?"
        self.draft.info_answer = {"claim_number": claim.claim_number, "answer": text, "readback_script": script, "sent": False}
        await self._notify()
        return {"ready": True, "readback_token": token, "readback_script": script,
                "next_step": "Read it back and wait for an explicit yes, then call send_info_answer with the token."}

    async def send_info_answer(self, readback_token: str, confirmed: bool) -> dict:
        from app.services.claim_chain import ChainError, mechanic_answer

        p = self._info_pending
        if p is None or readback_token != p["token"]:
            return {"sent": False, "error": "Read the answer back first with prepare_info_answer."}
        if not confirmed:
            return {"sent": False, "error": "The mechanic has not confirmed."}
        # Only a turn after this read-back (or a press on screen, which sets turns to -1) counts: a confirmation left
        # over from an earlier report in the same session must not send this answer.
        if not self.draft.mechanic_turns > p["turns"]:
            return {"sent": False, "error": "The mechanic has not answered the read-back yet. Wait for their yes."}
        mech_name = (self.job_card or {}).get("mechanic_name") or "Mechanic"
        async with session_factory()() as db:
            from app.models import Mechanic

            mech = await db.get(Mechanic, self.mechanic_id)
            mech_name = mech.full_name if mech else mech_name
            try:
                claim = await mechanic_answer(db, p["claim_number"], mech_name, p["answer"])
            except ChainError as exc:
                return {"sent": False, "error": str(exc)}
        self._info_pending = None
        self.draft.info_answer = {**(self.draft.info_answer or {}), "sent": True, "stage": claim.stage}
        self.draft.info_requests = [r for r in self.draft.info_requests if r["claim_number"] != claim.claim_number]
        await self._notify()
        return {"sent": True, "claim_number": claim.claim_number, "stage": claim.stage,
                "confirmation_script": f"Sent. The showroom has your answer on {claim.claim_number}."}

    async def discard_claim_draft(self, reason: str | None = None) -> dict:
        previous = self.draft.claim_number
        turns = self.draft.mechanic_turns
        self.draft = ClaimDraft(mechanic_turns=turns)
        await self._event(EventType.DRAFT_RESET, f"Claim draft discarded{': ' + reason if reason else ''}", payload={"previous_claim": previous})
        await self._notify()
        return {"discarded": True, "draft": self._draft_state()}

    # ------------------------------------------------------------------ lifecycle

    async def close(self, status: VoiceSessionStatus) -> None:
        await self.persist_snapshot(status=status.value, ended_at=utcnow())
