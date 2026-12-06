"""Showroom (service advisor) agent workflow.

The service advisor talks to the agent while the customer is at the desk. The agent can:
  * book a sale: a car of the named model is taken from this showroom's stock (its build record already exists)
    and handed to the customer, which creates the purchase history and starts the standard warranty;
  * open a claim ticket (job card): a sold vehicle comes in with a complaint; the mechanic reports the failure;
  * review a ticket: the mechanic's report and the agent's analysis against the manufacturer's warranty terms
    (free under warranty, customer pays, or more information needed from the mechanic);
  * act on a ticket: submit it to the manufacturer for reimbursement, close it as customer-pay, ask the mechanic,
    or answer the manufacturer's question.

Same safety pattern as the mechanic agent: the model only proposes; code validates, reads back, and writes
nothing until the advisor has answered the read-back.
"""

from __future__ import annotations

import logging
import re
import secrets
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.orm import selectinload

from app.db.base import utcnow
from app.db.session import session_factory
from app.models import JobCard, Vehicle, VoiceSession, WarrantyClaim
from app.models.enums import ClaimStage, EventActor, EventType, JobCardStatus, VoiceSessionStatus
from app.services.warranty_checks import claim_checks
from app.services import vehicle_registry
from app.services.audit_trail import record_event
from app.services.claim_chain import ChainError, dealer_action
from app.services.showroom_records import STANDARD_PLAN, RecordError, open_job_card, record_sale

logger = logging.getLogger(__name__)

@dataclass
class ShowroomDraft:
    status: str = "COLLECTING"  # COLLECTING | AWAITING_CONFIRMATION | SUBMITTED
    action: str | None = None  # SALE | JOB_CARD | TICKET_ACTION
    vehicle: dict | None = None  # resolved vehicle summary shown on screen
    sale: dict | None = None
    job_card: dict | None = None
    ticket: dict | None = None  # claim ticket under review: mechanic report + verdict
    ticket_action: dict | None = None
    stock: list[dict] = field(default_factory=list)
    readback_token: str | None = None
    readback_script: str | None = None
    mechanic_turns: int = 0  # speaker turns (same counter name as the mechanic draft, shared by gateway and UI)
    turns_at_readback: int | None = None
    ui_confirmed: bool = False
    result: dict | None = None  # last record written
    history: list[dict] = field(default_factory=list)  # everything recorded in this session
    claim_number: str | None = None  # unused; keeps the session interface uniform

    def to_public_dict(self) -> dict:
        data = asdict(self)
        data["kind"] = "showroom"
        data.pop("turns_at_readback", None)
        return data


def _norm(text: str | None) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", text or "").upper()


TICKET_ACTIONS = {
    "SUBMIT": "submit it to the manufacturer for warranty reimbursement",
    "CUSTOMER_PAY": "close it as a paid repair; the customer pays",
    "ASK_MECHANIC": "send the question to the mechanic",
    "ANSWER": "send this answer to the manufacturer",
}


def ticket_summary(c: WarrantyClaim) -> dict:
    job = c.__dict__.get("job_card")
    return {
        "claim_number": c.claim_number,
        "job_number": job.job_number if job else None,
        "complaint": job.complaint if job else None,
        "registration_number": c.vehicle.registration_number or c.vehicle.vin,
        "model": c.vehicle.model,
        "customer_name": c.vehicle.customer_name,
        "sale_date": c.vehicle.sale_date.isoformat() if c.vehicle.sale_date else None,
        "mechanic": c.mechanic.full_name if c.mechanic else None,
        "part": c.part.name if c.part else c.reported_part_number,
        "failure": c.failure_description,
        "cause": c.cause_category,
        "odometer_km": c.odometer_km,
        "amount": float(c.claim_amount),
        "verdict": c.verdict,
        "verdict_reasons": c.verdict_reasons or [],
        "stage": c.stage,
        "info_thread": c.info_thread or [],
    }


def vehicle_summary(v: Vehicle, open_jobs: list[JobCard] | None = None, claims: list[WarrantyClaim] | None = None) -> dict:
    policy = vehicle_registry.active_policy(v)
    return {
        "vin": v.vin,
        "registration_number": v.registration_number,
        "model": v.model,
        "variant": v.variant,
        "build_date": v.build_date.isoformat(),
        "sold": v.sale_date is not None,
        "sale_date": v.sale_date.isoformat() if v.sale_date else None,
        "customer_name": v.customer_name,
        "customer_phone": v.customer_phone,
        "odometer_km": v.last_recorded_odometer_km,
        "warranty_plan": policy.plan_name if policy else None,
        "warranty_until": (policy.start_date + timedelta(days=round(policy.duration_months * 30.44))).isoformat() if policy else None,
        "warranty_km_limit": policy.km_limit if policy else None,
        "colour": v.colour,
        "fitted_parts": len(v.components),
        "open_job_cards": [j.job_number for j in (open_jobs or [])],
        "previous_claims": [
            {"claim_number": c.claim_number, "status": c.status, "repair_date": c.repair_date.isoformat()} for c in (claims or [])
        ],
    }


class ShowroomWorkflow:
    def __init__(self, *, voice_session_id: uuid.UUID, advisor_name: str, dealership_id: uuid.UUID | None = None) -> None:
        self.voice_session_id = voice_session_id
        self.advisor_name = advisor_name
        self.dealership_id = dealership_id
        self.repair_date = date.today()
        self.draft = ShowroomDraft()
        self._pending: dict | None = None
        self._listeners: list[Callable[[Any], Awaitable[None]]] = []

    # ------------------------------------------------------------------ plumbing (same interface as the mechanic workflow)

    def add_listener(self, listener) -> None:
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

    def submit_on_screen(self) -> tuple[str, dict] | None:
        """The user pressed Submit under the read-back: same gate as a spoken yes."""
        if self.draft.status != "AWAITING_CONFIRMATION" or not self._pending:
            return None
        self.draft.ui_confirmed = True
        return "confirm_pending", {"readback_token": self._pending["token"], "confirmed": True}

    def register_mechanic_turn(self) -> None:
        self.draft.mechanic_turns += 1

    async def register_ui_confirmation(self) -> dict:
        if self.draft.status != "AWAITING_CONFIRMATION":
            return {"accepted": False, "reason": "No read-back is awaiting confirmation"}
        self.draft.ui_confirmed = True
        await self._event(EventType.MECHANIC_CONFIRMED, "Advisor confirmed the read-back on screen", EventActor.SHOWROOM)
        await self._notify()
        return {"accepted": True}

    def has_output(self) -> bool:
        return bool(self.draft.history)

    async def close(self, status: VoiceSessionStatus) -> None:
        await self.persist_snapshot(status=status.value, ended_at=utcnow())

    def _open_readback(self, action: str, data: dict, script: str) -> dict:
        token = secrets.token_hex(4)
        self._pending = {"action": action, "data": data, "token": token}
        d = self.draft
        d.status, d.action, d.readback_token, d.readback_script = "AWAITING_CONFIRMATION", action, token, script
        d.turns_at_readback, d.ui_confirmed = d.mechanic_turns, False
        return {
            "ready": True, "readback_token": token, "readback_script": script,
            "next_step": "Read the script back and wait for an explicit yes. Then call confirm_pending with this token.",
        }

    def _reset_pending(self) -> None:
        self._pending = None
        d = self.draft
        d.status, d.readback_token, d.readback_script, d.turns_at_readback, d.ui_confirmed = "COLLECTING", None, None, None, False

    @staticmethod
    async def _history(db, vehicle_id: uuid.UUID) -> tuple[list[JobCard], list[WarrantyClaim]]:
        jobs = (await db.execute(
            select(JobCard).where(JobCard.vehicle_id == vehicle_id, JobCard.status == JobCardStatus.OPEN.value)
        )).scalars().all()
        claims = (await db.execute(
            select(WarrantyClaim).where(WarrantyClaim.vehicle_id == vehicle_id).order_by(WarrantyClaim.repair_date.desc()).limit(5)
        )).scalars().all()
        return list(jobs), list(claims)

    # ------------------------------------------------------------------ tools

    async def _find(self, db, identifier: str):
        """Registration / VIN first, then the customer's name (vehicles sold or serviced here first)."""
        match = await vehicle_registry.find_vehicle(db, identifier or "")
        if match.vehicle is None and len((identifier or "").strip()) >= 3:
            rows = (await db.execute(
                select(Vehicle).options(selectinload(Vehicle.components), selectinload(Vehicle.warranty_policies))
                .where(Vehicle.customer_name.ilike(f"%{identifier.strip()}%"))
                .order_by((Vehicle.dealership_id == self.dealership_id).desc(), Vehicle.sale_date.desc()).limit(5)
            )).scalars().all()
            if len(rows) == 1:
                match.vehicle, match.match_quality = rows[0], "customer_name"
            elif rows:
                match.candidates = list(rows)
        return match

    async def list_stock(self, model: str | None = None) -> dict:
        async with session_factory()() as db:
            stmt = select(Vehicle).where(Vehicle.sale_date.is_(None)).order_by(Vehicle.model, Vehicle.build_date)
            if self.dealership_id:
                stmt = stmt.where(Vehicle.dealership_id == self.dealership_id)
            if model:
                stmt = stmt.where(or_(Vehicle.model.ilike(f"%{model.strip()}%"), Vehicle.variant.ilike(f"%{model.strip()}%")))
            cars = (await db.execute(stmt)).scalars().all()
        stock = [{"vin": v.vin, "model": v.model, "variant": v.variant, "colour": v.colour,
                  "build_date": v.build_date.isoformat()} for v in cars]
        models: dict[str, dict] = {}
        for v in cars:
            m = models.setdefault(v.model, {"model": v.model, "in_stock": 0, "variants": [], "colours": []})
            m["in_stock"] += 1
            for key, val in (("variants", v.variant), ("colours", v.colour)):
                if val and val not in m[key]:
                    m[key].append(val)
        self.draft.stock = stock
        await self._notify()
        return {"count": len(stock), "models": list(models.values()), "stock": stock,
                "next_step": "Tell the advisor which models and colours are available." if stock
                else "Nothing in stock matches; tell the advisor."}

    async def lookup_vehicle(self, vehicle_identifier: str) -> dict:
        async with session_factory()() as db:
            match = await self._find(db, vehicle_identifier)
            if match.vehicle is None:
                return {
                    "found": False, "match_quality": match.match_quality,
                    "candidates": [v.registration_number or v.vin for v in match.candidates[:5]],
                    "next_step": "Ask the advisor to repeat the registration number, VIN or customer name.",
                }
            v = match.vehicle
            jobs, claims = await self._history(db, v.id)
            summary = vehicle_summary(v, jobs, claims)
        self.draft.vehicle = summary
        await self._notify()
        return {
            "found": True, "match_quality": match.match_quality, "vehicle": summary,
            "next_step": (
                "Unsold showroom stock: book it with capture_sale when the advisor gives the customer details."
                if not summary["sold"] else "Tell the advisor the key history in one sentence, then capture the complaint."
            ),
        }

    async def capture_sale(self, customer_name: str, model: str | None = None, vin: str | None = None,
                           colour: str | None = None, registration_number: str | None = None,
                           customer_phone: str | None = None, sale_date: str | None = None) -> dict:
        """Book a car for a customer: a stock car of the named model (or the given VIN) from this showroom."""
        name = (customer_name or "").strip()
        if not name:
            return {"ready": False, "error": "Ask for the customer's name."}
        if not (vin or model):
            return {"ready": False, "error": "Ask which model the customer booked."}
        reg_key = _norm(registration_number) or None
        try:
            sold_on = date.fromisoformat(sale_date) if sale_date else date.today()
        except ValueError:
            sold_on = date.today()
        async with session_factory()() as db:
            if vin:
                v = (await vehicle_registry.find_vehicle(db, _norm(vin))).vehicle
                if v is None:
                    return {"ready": False, "error": "No build record found for that VIN. Ask the advisor to read it again."}
                if v.sale_date is not None:
                    return {"ready": False, "error": (
                        f"This vehicle was already sold on {v.sale_date.isoformat()} to {v.customer_name}. Nothing to record.")}
            else:
                stmt = (select(Vehicle).options(selectinload(Vehicle.components), selectinload(Vehicle.warranty_policies))
                        .where(Vehicle.sale_date.is_(None),
                               or_(Vehicle.model.ilike(f"%{model.strip()}%"), Vehicle.variant.ilike(f"%{model.strip()}%")))
                        .order_by(Vehicle.build_date))
                if self.dealership_id:
                    stmt = stmt.where(Vehicle.dealership_id == self.dealership_id)
                cars = list((await db.execute(stmt)).scalars().all())
                if colour:
                    cars = sorted(cars, key=lambda c: (colour.strip().lower() not in (c.colour or "").lower()))
                if not cars:
                    return {"ready": False, "error": f"No {model} is in stock at this showroom. Offer the models from list_stock."}
                v = cars[0]
            if reg_key:
                taken = (await db.execute(
                    select(func.count()).select_from(Vehicle).where(Vehicle.registration_number == reg_key)
                )).scalar_one()
                if taken:
                    return {"ready": False, "error": f"Registration {reg_key} is already used by another vehicle. Ask the advisor to check it."}
            self.draft.vehicle = vehicle_summary(v)
        data = {
            "vehicle_id": str(v.id), "vin": v.vin, "model": v.model, "variant": v.variant, "colour": v.colour,
            "customer_name": name, "customer_phone": _norm(customer_phone) or None, "registration_number": reg_key,
            "sale_date": sold_on.isoformat(), "warranty_plan": STANDARD_PLAN[0],
        }
        self.draft.sale, self.draft.job_card, self.draft.ticket_action = data, None, None
        script = (
            f"Booking: {v.model} {v.variant}" + (f" in {v.colour}" if v.colour else "") + f", VIN ending {v.vin[-6:]}, "
            f"for {name}" + (f", registration {reg_key}" if reg_key else ", registration to follow") +
            f", sold on {sold_on.isoformat()}. The standard warranty of three years or one lakh kilometres starts on that day. Correct?"
        )
        result = self._open_readback("SALE", data, script)
        await self._event(EventType.READBACK_PREPARED, f"Sale read-back: {script}", payload=data)
        await self._notify()
        return result

    async def capture_job_card(self, vehicle_identifier: str, complaint: str, odometer_km: int | None = None,
                               customer_phone: str | None = None) -> dict:
        if not (complaint or "").strip():
            return {"ready": False, "error": "Ask what problem the customer reported."}
        async with session_factory()() as db:
            match = await self._find(db, vehicle_identifier)
            if match.vehicle is None:
                cands = [f"{x.registration_number or x.vin} ({x.customer_name})" for x in match.candidates[:5]]
                return {"ready": False, "error": "Vehicle not found" + (
                    f"; did you mean {', '.join(cands)}?" if cands else ". Ask for the registration again.")}
            v = match.vehicle
            if v.sale_date is None:
                return {"ready": False, "error": "This vehicle is unsold stock, so there is no customer warranty yet. Record the sale first."}
            jobs, claims = await self._history(db, v.id)
            if jobs:
                return {"ready": False, "blocked": True, "existing_job_card": jobs[0].job_number, "error": (
                    f"Job card {jobs[0].job_number} is already open for this vehicle ({jobs[0].complaint}). "
                    "No new job card is needed.")}
            summary = vehicle_summary(v, [], claims)
        km = None
        if odometer_km not in (None, ""):
            try:
                km = int(round(float(str(odometer_km).replace(",", ""))))
            except ValueError:
                return {"ready": False, "error": "Odometer was not a number; ask again."}
        if km is not None and km < v.last_recorded_odometer_km:
            return {"ready": False, "error": (
                f"Odometer {km:,} km is below the last recorded {v.last_recorded_odometer_km:,} km. Ask the advisor to re-check.")}
        self.draft.vehicle = summary
        data = {
            "vehicle_id": str(v.id), "registration_number": v.registration_number, "model": v.model,
            "customer_name": v.customer_name, "complaint": complaint.strip(), "odometer_km": km,
            "customer_phone": _norm(customer_phone) or None, "warranty_plan": summary["warranty_plan"],
            "warranty_until": summary["warranty_until"],
        }
        self.draft.job_card, self.draft.sale, self.draft.ticket_action = data, None, None
        script = (
            f"Claim ticket for {v.registration_number or v.vin} ({v.model}), customer {v.customer_name}: {data['complaint']}"
            + (f", {km:,} km" if km is not None else "") + ". It goes to the mechanic for inspection. Correct?"
        )
        result = self._open_readback("JOB_CARD", data, script)
        result["vehicle_history"] = summary
        await self._event(EventType.READBACK_PREPARED, f"Job card read-back: {script}", payload=data)
        await self._notify()
        return result

    async def _load_ticket(self, db, ticket_ref: str) -> WarrantyClaim | None:
        key = (ticket_ref or "").strip().upper().replace(" ", "")
        stmt = select(WarrantyClaim).options(
            selectinload(WarrantyClaim.vehicle), selectinload(WarrantyClaim.job_card), selectinload(WarrantyClaim.part),
            selectinload(WarrantyClaim.mechanic))
        if key.startswith("J"):
            stmt = stmt.join(JobCard, WarrantyClaim.job_card_id == JobCard.id).where(JobCard.job_number == key)
        else:
            stmt = stmt.where(WarrantyClaim.claim_number == key)
        if self.dealership_id:
            stmt = stmt.where(WarrantyClaim.dealership_id == self.dealership_id)
        return (await db.execute(stmt)).scalars().first()

    async def review_ticket(self, ticket_ref: str | None = None) -> dict:
        """The mechanic's report on a claim ticket and the agent's analysis against the warranty terms.

        Without a ticket number: the oldest ticket waiting for the showroom, plus the list of all waiting ones."""
        waiting: list[str] = []
        async with session_factory()() as db:
            if not (ticket_ref or "").strip():
                stmt = select(WarrantyClaim.claim_number).where(
                    WarrantyClaim.stage.in_([ClaimStage.AWAITING_DEALER.value, ClaimStage.INFO_FROM_DEALER.value]))
                if self.dealership_id:
                    stmt = stmt.where(WarrantyClaim.dealership_id == self.dealership_id)
                waiting = list((await db.execute(stmt.order_by(WarrantyClaim.created_at))).scalars().all())
                if not waiting:
                    return {"found": False, "waiting": [], "next_step": "Nothing is waiting for the showroom. Tell the advisor."}
                ticket_ref = waiting[0]
            claim = await self._load_ticket(db, ticket_ref)
            if claim is None:
                job = (await db.execute(select(JobCard).where(JobCard.job_number == (ticket_ref or "").strip().upper()))).scalar_one_or_none()
                if job is not None:
                    return {"found": True, "reported": False,
                            "next_step": f"Job card {job.job_number} has no mechanic report yet; it is waiting on the workbench."}
                return {"found": False, "error": "No claim ticket with that number at this showroom. Ask for the claim or job card number."}
            t = ticket_summary(claim)
            t.update(await claim_checks(db, claim))
        self.draft.ticket = t
        await self._notify()
        advice = {
            "WARRANTY": "Covered by the warranty: free for the customer. Suggest submitting it to the manufacturer.",
            "CUSTOMER_PAY": "Not covered by the warranty terms: the customer pays. Suggest closing it as a paid repair.",
            "NEED_INFO": "The report is not clear enough to decide. Suggest asking the mechanic.",
        }.get(t["verdict"] or "", "")
        closed = {
            "CUSTOMER_PAY": "This ticket is already closed as a paid repair; no further action is possible.",
            "WITH_MANUFACTURER": "Already submitted; the manufacturer is verifying it. Nothing to do now.",
            "REIMBURSED": "The manufacturer has already reimbursed the showroom for it.",
            "REJECTED": "The manufacturer rejected it.",
            "INFO_FROM_MECHANIC": "A question is already with the mechanic; wait for the answer.",
            "INFO_FROM_DEALER": "The manufacturer asked the showroom a question: answer it, or ask the mechanic first.",
            "VOIDED": "This claim was voided.",
        }.get(t["stage"])
        if closed:
            advice = closed
        passed = len(t["checks"]) - len(t["failed_checks"])
        return {"found": True, "reported": True, "ticket": t, "waiting": waiting,
                "next_step": (f"Stage {t['stage']}. Warranty contract checks: {passed} of {len(t['checks'])} passed"
                              f"{' (failed: ' + ', '.join(t['failed_checks']) + ')' if t['failed_checks'] else ''}. {advice} "
                              "Tell the advisor the finding, the checks and the verdict in two sentences.")}

    async def prepare_ticket_action(self, ticket_ref: str, action: str, note: str | None = None) -> dict:
        action = (action or "").strip().upper()
        if action not in TICKET_ACTIONS:
            return {"ready": False, "error": f"Action must be one of {', '.join(TICKET_ACTIONS)}."}
        async with session_factory()() as db:
            claim = await self._load_ticket(db, ticket_ref)
            if claim is None:
                return {"ready": False, "error": "No reported claim ticket with that number at this showroom."}
            t = ticket_summary(claim)
        allowed = {"SUBMIT": [ClaimStage.AWAITING_DEALER], "CUSTOMER_PAY": [ClaimStage.AWAITING_DEALER],
                   "ASK_MECHANIC": [ClaimStage.AWAITING_DEALER, ClaimStage.INFO_FROM_DEALER],
                   "ANSWER": [ClaimStage.INFO_FROM_DEALER]}[action]
        if t["stage"] not in allowed:
            return {"ready": False, "error": f"Ticket {t['claim_number']} is at stage {t['stage']}; {action} is not possible now."}
        if action == "SUBMIT" and t["verdict"] == "CUSTOMER_PAY":
            return {"ready": False, "error": "Not covered by the warranty terms, so it cannot be submitted. Offer customer-pay instead."}
        if action in ("ASK_MECHANIC", "ANSWER") and not (note or "").strip():
            return {"ready": False, "error": "Ask the advisor what to write."}
        if action == "SUBMIT" and t["verdict"] == "NEED_INFO" and not (note or "").strip():
            return {"ready": False, "error": "The analysis needs more information. Ask the advisor why it should still be submitted."}
        data = {"claim_number": t["claim_number"], "action": action, "note": (note or "").strip() or None}
        self.draft.ticket, self.draft.ticket_action = t, data
        self.draft.sale = self.draft.job_card = None
        script = (f"Ticket {t['claim_number']} for {t['registration_number']}: {TICKET_ACTIONS[action]}"
                  + (f", with the note: {data['note']}" if data["note"] else "")
                  + (f". Amount Rs {t['amount']:,.0f}" if action == "SUBMIT" else "") + ". Correct?")
        result = self._open_readback("TICKET_ACTION", data, script)
        await self._event(EventType.READBACK_PREPARED, f"Ticket action read-back: {script}", payload=data)
        await self._notify()
        return result

    async def ask_mechanic(self, question: str | None = None, ticket_ref: str | None = None) -> dict:
        """Clarification from the showroom to the mechanic: the same read-back gate as every other ticket action."""
        if not (question or "").strip():
            return {"ready": False, "error": "Ask the advisor what to ask the mechanic."}
        ref = (ticket_ref or "").strip() or (self.draft.ticket or {}).get("claim_number")
        if not ref:
            return {"ready": False, "error": "Which ticket? Ask for the claim or job card number."}
        async with session_factory()() as db:
            claim = await self._load_ticket(db, ref)
            if claim is None:
                job = (await db.execute(select(JobCard).where(JobCard.job_number == ref.strip().upper()))).scalar_one_or_none()
                if job is not None:
                    return {"ready": False, "error": f"Job card {job.job_number} has no mechanic report yet; "
                                                     "the mechanic is still inspecting it."}
                return {"ready": False, "error": "No claim ticket with that number at this showroom."}
            if claim.stage == ClaimStage.INFO_FROM_MECHANIC.value:
                return {"ready": False, "error": f"A question is already on the mechanic's workbench for {claim.claim_number}; "
                                                 "wait for the answer. review_ticket shows it when it arrives."}
        return await self.prepare_ticket_action(ref, "ASK_MECHANIC", question)

    async def confirm_pending(self, readback_token: str, confirmed: bool) -> dict:
        p, d = self._pending, self.draft
        blocked = None
        if p is None or d.status != "AWAITING_CONFIRMATION":
            blocked = "Nothing is waiting for confirmation. Prepare the booking, ticket or ticket action first."
        elif readback_token != p["token"]:
            blocked = "Read-back token does not match the latest read-back. Read it back again."
        elif not confirmed:
            blocked = "The advisor has not confirmed. Ask them to confirm or correct."
        elif not (d.ui_confirmed or (d.turns_at_readback is not None and d.mechanic_turns > d.turns_at_readback)):
            blocked = "The advisor has not answered the read-back yet. Wait for their spoken yes."
        if blocked:
            await self._event(EventType.SUBMISSION_BLOCKED, f"Showroom write blocked: {blocked}")
            return {"saved": False, "error": blocked}
        data = p["data"]
        if p["action"] == "TICKET_ACTION":
            async with session_factory()() as db:
                try:
                    claim = await dealer_action(db, data["claim_number"], data["action"], self.advisor_name, data["note"])
                except ChainError as exc:
                    self._reset_pending()
                    await self._notify()
                    return {"saved": False, "error": str(exc)}
            result = {"kind": "TICKET_ACTION", "claim_number": claim.claim_number, "action": data["action"], "stage": claim.stage}
            say = {"SUBMIT": f"Ticket {claim.claim_number} is submitted to the manufacturer for reimbursement.",
                   "CUSTOMER_PAY": f"Ticket {claim.claim_number} is closed as a paid repair.",
                   "ASK_MECHANIC": f"The question is on the mechanic's workbench for {claim.claim_number}.",
                   "ANSWER": f"The answer is sent to the manufacturer for {claim.claim_number}."}[data["action"]]
            self._reset_pending()
            d.status, d.result = "SUBMITTED", result
            d.history.append(result)
            await self._notify()
            return {"saved": True, **result, "confirmation_script": say}
        try:
            async with session_factory()() as db:
                if p["action"] == "SALE":
                    result = await record_sale(
                        db, uuid.UUID(data["vehicle_id"]), customer_name=data["customer_name"], customer_phone=data["customer_phone"],
                        registration_number=data["registration_number"], sale_date=date.fromisoformat(data["sale_date"]),
                        dealership_id=self.dealership_id, by=self.advisor_name, voice_session_id=self.voice_session_id)
                    self.draft.vehicle = {**(self.draft.vehicle or {}), "sold": True, "customer_name": result["customer_name"],
                                          "customer_phone": data["customer_phone"], "sale_date": result["sale_date"],
                                          "registration_number": result["registration_number"], "warranty_plan": result["warranty_plan"]}
                    say = (f"Booked. {result['model']} {result['registration_number'] or result['vin']} now belongs to "
                           f"{result['customer_name']}, and the standard warranty has started. It is in the vehicle history.")
                else:
                    result = await open_job_card(
                        db, uuid.UUID(data["vehicle_id"]), complaint=data["complaint"], odometer_km=data["odometer_km"],
                        customer_phone=data["customer_phone"], opened_by=self.advisor_name, dealership_id=self.dealership_id,
                        voice_session_id=self.voice_session_id)
                    say = (f"Claim ticket {result['job_number']} opened for {result['registration_number']}. "
                           "It is on the mechanic's workbench for inspection.")
        except RecordError as exc:
            self._reset_pending()
            await self._notify()
            return {"saved": False, "error": str(exc)}
        self._reset_pending()
        d.status, d.result = "SUBMITTED", result
        d.history.append(result)
        await self._notify()
        return {"saved": True, **result, "confirmation_script": say}

    async def discard_draft(self, reason: str | None = None) -> dict:
        history, turns = self.draft.history, self.draft.mechanic_turns
        self._pending = None
        self.draft = ShowroomDraft(mechanic_turns=turns, history=history)
        await self._event(EventType.DRAFT_RESET, f"Showroom draft discarded{': ' + reason if reason else ''}")
        await self._notify()
        return {"discarded": True}
