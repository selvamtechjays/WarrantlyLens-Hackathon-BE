"""Manufacturer (warranty operations) agent workflow: the WarrantyLens process, driven by voice.

1. Verify a dealer claim: review_dealer_claim lays out the checks (warranty cover, mileage, mechanic report, warranty
   analysis, repeat repair, showroom note) and a recommendation; the manager decides APPROVE (reimburse the dealer),
   REJECT or ASK_DEALER with prepare_claim_decision.
2. Supplier recovery on a reimbursed claim, step by step: trace_supplier (part -> supplier, batch, batch failure rate,
   earlier recoveries), check_supplier_contract (window, exclusions, amount owed -> recommendation), then
   prepare_recovery_decision: RECOVER (send to the supplier), NO_RECOVERY, or NEEDS_INFO (ask the dealership).
Every write is read back and saved only after the manager's spoken yes (confirm_pending). Questions over claims,
batches, suppliers and dealerships are answered from the records.
"""

from __future__ import annotations

import logging
import secrets
import uuid
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from app.db.base import utcnow
from app.db.session import session_factory
from app.models import (
    Dealership, RecoveryDecision, Supplier, SupplierContract, SupplierRecovery, Vehicle, VoiceSession, WarrantyClaim,
)
from app.models.enums import ClaimStage, EventActor, EventType, VoiceSessionStatus
from app.recovery.schema import REASON_TEXT
from app.recovery.tools import RecoveryTools
from app.services import batch_traceability
from app.services.audit_trail import record_event
from app.services.claim_chain import ChainError, manufacturer_action
from app.services.warranty_checks import claim_checks

logger = logging.getLogger(__name__)
WAITING_ON_DEALER = (ClaimStage.INFO_FROM_DEALER.value, ClaimStage.INFO_FROM_MECHANIC.value)


CLAIM_ACTIONS = ("APPROVE", "REJECT", "ASK_DEALER")
RECOVERY_DECISIONS = ("RECOVER", "NO_RECOVERY", "NEEDS_INFO")
SENT_TO_SUPPLIER = ("SUBMITTED_TO_SUPPLIER", "RECOVERED")


@dataclass
class ManufacturerDraft:
    status: str = "COLLECTING"  # COLLECTING | AWAITING_CONFIRMATION | SUBMITTED
    view: dict | None = None  # latest answer to a question: {"tool", "title", "data"}
    claim: dict | None = None  # the dealer claim being verified, with its checks
    recovery: dict | None = None  # the supplier recovery being worked: trace, contract, recommendation
    decision: dict | None = None  # what is being read back: {"kind": CLAIM|RECOVERY, "claim_number", "action", ...}
    action: str | None = None
    readback_token: str | None = None
    readback_script: str | None = None
    mechanic_turns: int = 0  # speaker turns (shared counter name with the other agents)
    turns_at_readback: int | None = None
    ui_confirmed: bool = False
    history: list[dict] = field(default_factory=list)  # what this session wrote
    claim_number: str | None = None

    def to_public_dict(self) -> dict:
        data = asdict(self)
        data.pop("turns_at_readback", None)
        data["kind"] = "manufacturer"
        return data


def _money(v: Decimal | float | None) -> float:
    return float(v or 0)


class ManufacturerWorkflow:
    def __init__(self, *, voice_session_id: uuid.UUID, user_name: str, recovery_planner: str | None = None) -> None:
        self.voice_session_id = voice_session_id
        self.user_name = user_name
        self.recovery_planner = recovery_planner
        self.draft = ManufacturerDraft()
        self._listeners: list = []
        self._pending: dict | None = None
        self._recovery: dict[str, dict] = {}  # claim number -> steps and recommendation from this session's checks

    # ------------------------------------------------------------------ plumbing
    def add_listener(self, listener) -> None:
        self._listeners.append(listener)

    async def _show(self, tool: str, title: str, data: Any) -> None:
        self.draft.view = {"tool": tool, "title": title, "data": data}
        await self._notify()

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
        await record_event(EventType.MECHANIC_CONFIRMED, EventActor.MANUFACTURER, "Manager confirmed the read-back on screen",
                           voice_session_id=self.voice_session_id)
        await self._notify()
        return {"accepted": True}

    def has_output(self) -> bool:
        return bool(self.draft.history) or self.draft.view is not None

    async def close(self, status: VoiceSessionStatus) -> None:
        await self.persist_snapshot(status=status.value, ended_at=utcnow())

    # ------------------------------------------------------------------ tools
    async def claims_overview(self) -> dict:
        async with session_factory()() as db:
            rows = (await db.execute(
                select(WarrantyClaim.stage, Dealership.name, func.count(), func.coalesce(func.sum(WarrantyClaim.claim_amount), 0))
                .join(Dealership, WarrantyClaim.dealership_id == Dealership.id, isouter=True)
                .group_by(WarrantyClaim.stage, Dealership.name)
            )).all()
        by_stage: dict[str, dict] = defaultdict(lambda: {"claims": 0, "amount": 0.0})
        by_dealer: dict[str, dict] = defaultdict(lambda: {"waiting_for_us": 0, "waiting_on_dealer": 0, "reimbursed": 0.0})
        for stage, dealer, count, amount in rows:
            by_stage[stage]["claims"] += count
            by_stage[stage]["amount"] += _money(amount)
            d = by_dealer[dealer or "Unassigned"]
            if stage == ClaimStage.WITH_MANUFACTURER.value:
                d["waiting_for_us"] += count
            elif stage in WAITING_ON_DEALER:
                d["waiting_on_dealer"] += count
            elif stage == ClaimStage.REIMBURSED.value:
                d["reimbursed"] += _money(amount)
        out = {"by_stage": dict(by_stage), "by_dealership": dict(by_dealer)}
        await self._show("claims_overview", "Claims overview", out)
        return out

    async def claim_detail(self, claim_number: str) -> dict:
        async with session_factory()() as db:
            c = (await db.execute(select(WarrantyClaim).options(
                selectinload(WarrantyClaim.vehicle), selectinload(WarrantyClaim.part), selectinload(WarrantyClaim.supplier),
                selectinload(WarrantyClaim.mechanic), selectinload(WarrantyClaim.dealership),
                selectinload(WarrantyClaim.recovery)).where(WarrantyClaim.claim_number == (claim_number or "").strip().upper())
            )).scalar_one_or_none()
            if c is None:
                return {"found": False, "error": f"No claim {claim_number}."}
            out = {
                "claim_number": c.claim_number, "stage": c.stage, "dealership": c.dealership.name if c.dealership else None,
                "vehicle": c.vehicle.registration_number or c.vehicle.vin, "model": c.vehicle.model,
                "sale_date": c.vehicle.sale_date.isoformat() if c.vehicle.sale_date else None,
                "mechanic": c.mechanic.full_name if c.mechanic else None, "failure": c.failure_description,
                "part": c.part.name if c.part else c.reported_part_number, "supplier": c.supplier.name if c.supplier else None,
                "batch": c.batch_code, "odometer_km": c.odometer_km, "amount": _money(c.claim_amount),
                "verdict": c.verdict, "verdict_reasons": c.verdict_reasons or [], "info_thread": c.info_thread or [],
                "reimbursed": _money(c.reimbursed_amount) if c.reimbursed_amount else None,
                "recovery": {"status": c.recovery.status, "amount": _money(c.recovery.recoverable_amount)} if c.recovery else None,
            }
        await self._show("claim_detail", f"Claim {out['claim_number']}", out)
        return {"found": True, **out}

    async def component_catalog(self, part: str | None = None, supplier: str | None = None) -> dict:
        """Every component we fit: which supplier makes it, the contract, batches and how many failed."""
        from app.models import Part, VehicleComponent

        async with session_factory()() as db:
            parts = (await db.execute(select(Part).order_by(Part.name))).scalars().all()
            rows = (await db.execute(
                select(VehicleComponent.part_id, Supplier.name, Supplier.code, VehicleComponent.batch_code, func.count())
                .join(Supplier, VehicleComponent.supplier_id == Supplier.id)
                .group_by(VehicleComponent.part_id, Supplier.name, Supplier.code, VehicleComponent.batch_code))).all()
            failed = dict(((r[0], r[1]), r[2]) for r in (await db.execute(
                select(WarrantyClaim.part_id, WarrantyClaim.batch_code, func.count(func.distinct(WarrantyClaim.vehicle_id)))
                .where(WarrantyClaim.part_id.is_not(None), WarrantyClaim.stage != ClaimStage.VOIDED.value)
                .group_by(WarrantyClaim.part_id, WarrantyClaim.batch_code))).all())
            contracts = (await db.execute(select(SupplierContract).options(selectinload(SupplierContract.supplier)))).scalars().all()
        out = []
        for p in parts:
            if part and part.strip().lower() not in (p.name + " " + p.part_number + " " + " ".join(p.aliases or [])).lower():
                continue
            mine = [r for r in rows if r[0] == p.id]
            sups = sorted({(r[1], r[2]) for r in mine})
            if supplier and not any(supplier.strip().lower() in (n + " " + c).lower() for n, c in sups):
                continue
            ct = next((c for c in contracts if c.part_category == p.category and any(c.supplier.code == code for _, code in sups)), None)
            out.append({
                "part_number": p.part_number, "component": p.name, "category": p.category.replace("_", " ").lower(),
                "in_house": p.in_house, "unit_cost": _money(p.unit_cost),
                "suppliers": [{"name": n, "code": c} for n, c in sups],
                "contract": {"number": ct.contract_number, "coverage": f"{ct.coverage_months} months / {ct.coverage_km:,} km",
                             "parts_pct": float(ct.part_recovery_pct), "labour_pct": float(ct.labour_recovery_pct),
                             "evidence": [e["label"] for e in (ct.evidence_required or [])]} if ct else None,
                "batches": [{"batch_code": r[3], "fitted": r[4], "failed": failed.get((p.id, r[3]), 0)} for r in sorted(mine, key=lambda r: r[3])],
            })
        await self._show("component_catalog", "Components and suppliers", {"components": out})
        return {"components": out, "count": len(out)}

    async def batch_risk(self, part: str | None = None, batch_code: str | None = None) -> dict:
        async with session_factory()() as db:
            if batch_code:
                out = await batch_traceability.trace_batch(db, batch_code.strip().upper())
                await self._show("batch_risk", f"Batch {batch_code.upper()}", out)
                return out
            rows = await batch_traceability.batch_summary(db, min_fitted=2)
        if part:
            key = part.strip().lower()
            rows = [r for r in rows if key in r["part_name"].lower() or key in r["part_number"].lower()]
        rows = [r for r in rows if r["vehicles_failed"]][:8]
        out = {"batches": rows}
        await self._show("batch_risk", f"Batches failing{' - ' + part if part else ''}", out)
        return out

    async def supplier_summary(self, supplier: str | None = None) -> dict:
        rows = await supplier_rows(supplier)
        out = {"suppliers": rows[:8]}
        await self._show("supplier_summary", "Suppliers", out)
        return out

    async def dealership_summary(self, dealership: str | None = None) -> dict:
        out = await dealership_rows(dealership)
        await self._show("dealership_summary", "Dealerships", {"dealerships": out})
        return {"dealerships": out}

    # ------------------------------------------------------------------ process 1: verify the dealer claim
    async def review_dealer_claim(self, claim_number: str | None = None) -> dict:
        async with session_factory()() as db:
            q = select(WarrantyClaim).options(
                selectinload(WarrantyClaim.vehicle).selectinload(Vehicle.warranty_policies), selectinload(WarrantyClaim.part),
                selectinload(WarrantyClaim.mechanic), selectinload(WarrantyClaim.dealership))
            waiting = (await db.execute(select(WarrantyClaim.claim_number).where(
                WarrantyClaim.stage == ClaimStage.WITH_MANUFACTURER.value).order_by(WarrantyClaim.filed_at))).scalars().all()
            if claim_number:
                c = (await db.execute(q.where(WarrantyClaim.claim_number == claim_number.strip().upper()))).scalar_one_or_none()
                if c is None:
                    return {"found": False, "error": f"No claim {claim_number}."}
            elif waiting:
                c = (await db.execute(q.where(WarrantyClaim.claim_number == waiting[0]))).scalar_one()
            else:
                return {"found": False, "waiting": [], "next_step": "No dealer claim is waiting for verification."}
            v = c.vehicle
            found = await claim_checks(db, c)
            last_dealer = next((m for m in reversed(c.info_thread or []) if m.get("from") == "showroom"), None)
            checks = found["checks"] + [
                {"check": "Showroom", "ok": True,
                 "detail": (last_dealer or {}).get("text") or c.dealer_note or f"Submitted by {c.dealer_decided_by or 'the showroom'}"},
            ]
            failed = [x["check"] for x in checks if not x["ok"]]
            if not failed:
                rec = "APPROVE"
            elif {"Warranty period", "Mileage", "Part covered", "Cause"} & set(failed) or c.verdict == "CUSTOMER_PAY":
                rec = "REJECT"
            else:
                rec = "ASK_DEALER"
            out = {
                "claim_number": c.claim_number, "stage": c.stage, "dealership": c.dealership.name if c.dealership else None,
                "vehicle": v.registration_number or v.vin, "model": v.model, "customer_name": v.customer_name,
                "mechanic": c.mechanic.full_name if c.mechanic else None, "part": c.part.name if c.part else c.reported_part_number,
                "failure": c.failure_description, "odometer_km": c.odometer_km, "repair_date": c.repair_date.isoformat(),
                "parts_cost": _money(c.part_cost), "labour_cost": _money(c.labour_cost), "amount": _money(c.claim_amount),
                "checks": checks, "failed_checks": failed, "part_evidence": found["part_evidence"],
                "warranty_contract": found["warranty_contract"],
                "recommendation": rec if c.stage == ClaimStage.WITH_MANUFACTURER.value else None,
                "waiting": [n for n in waiting if n != c.claim_number],
            }
        self.draft.claim, self.draft.claim_number = out, out["claim_number"]
        if self.draft.recovery and self.draft.recovery.get("claim_number") != out["claim_number"]:
            self.draft.recovery = None
        await self._notify()
        if out["stage"] == ClaimStage.WITH_MANUFACTURER.value:
            step = (f"Read the checks: {len(checks) - len(failed)} of {len(checks)} passed"
                    f"{' (failed: ' + ', '.join(failed) + ')' if failed else ''}. Recommend {rec}, then ask the manager's decision.")
        elif out["stage"] == ClaimStage.REIMBURSED.value:
            step = "Already reimbursed. The next step is supplier recovery: trace_supplier."
        else:
            step = f"This claim is at stage {out['stage']}; nothing to verify now."
        return {"found": True, **out, "next_step": step}

    async def prepare_claim_decision(self, claim_number: str, action: str, note: str | None = None) -> dict:
        action = (action or "").strip().upper()
        note = (note or "").strip() or None
        if action not in CLAIM_ACTIONS:
            return {"ready": False, "error": f"Action must be one of {', '.join(CLAIM_ACTIONS)}."}
        c = self.draft.claim
        key = (claim_number or "").strip().upper()
        if not c or c["claim_number"] != key:
            return {"ready": False, "error": f"Review {key} first with review_dealer_claim."}
        if c["stage"] != ClaimStage.WITH_MANUFACTURER.value:
            return {"ready": False, "error": f"{key} is at stage {c['stage']}; only claims waiting for verification can be decided."}
        if action == "REJECT" and not note:
            return {"ready": False, "error": "Say the reason for rejecting; it goes to the dealership."}
        if action == "ASK_DEALER" and not note:
            return {"ready": False, "error": "Say the question for the dealership."}
        if action == "APPROVE" and c["failed_checks"] and not note:
            return {"ready": False, "error": f"Checks failed ({', '.join(c['failed_checks'])}). Say why you approve anyway."}
        amount = f"Rs {c['amount']:,.0f}"
        script = {
            "APPROVE": f"Approve {key} from {c['dealership']}: reimburse the dealer {amount} for the {c['part']}. Correct?",
            "REJECT": f"Reject {key} from {c['dealership']}, reason: {note}. Correct?",
            "ASK_DEALER": f"Send {c['dealership']} this question on {key}: {note}. Correct?",
        }[action]
        return await self._open_readback("CLAIM", {"claim_number": key, "action": action, "note": note, "amount": c["amount"],
                                                   "dealership": c["dealership"]}, script)

    # ------------------------------------------------------------------ process 2: supplier recovery, step by step
    async def _reimbursed(self, db, key: str) -> WarrantyClaim | str:
        c = (await db.execute(select(WarrantyClaim).options(selectinload(WarrantyClaim.recovery))
                              .where(WarrantyClaim.claim_number == key))).scalar_one_or_none()
        if c is None:
            return f"No claim {key}."
        if c.stage != ClaimStage.REIMBURSED.value:
            return f"{key} is at stage {c.stage}; supplier recovery starts after the dealer is reimbursed."
        if c.recovery is not None and c.recovery.status in SENT_TO_SUPPLIER:
            return f"{key} is already with the supplier ({c.recovery.recovery_number}, {c.recovery.status.replace('_', ' ').lower()})."
        return c

    async def trace_supplier(self, claim_number: str) -> dict:
        from app.recovery.agent import _summary
        from app.recovery.schema import STAGES

        key = (claim_number or "").strip().upper()
        async with session_factory()() as db:
            c = await self._reimbursed(db, key)
            if isinstance(c, str):
                return {"error": c}
            tools = RecoveryTools(db)
            steps: list[dict] = []

            async def run(tool: str, **args) -> dict:
                result = await getattr(tools, tool)(**args)
                steps.append({"stage": STAGES.get(tool, tool), "tool": tool, "args": args, "result": result,
                              "summary": _summary(tool, result), "tool_ms": 0, "model_ms": 0, "tokens": 0})
                return result

            claim = await run("get_claim", claim_id=key)
            history = await run("get_vehicle_history", claim_id=key)
            pn = claim.get("part_number")
            found = await run("find_supplier", claim_id=key, part_number=pn) if pn else {"status": "UNKNOWN_PART"}
            dup = await run("check_recovery_history", claim_id=key, part_number=pn) if pn else {"already_recovered": False}
            batch = None
            if found.get("status") == "FOUND" and found.get("batch_code"):
                try:
                    t = await batch_traceability.trace_batch(db, found["batch_code"], found["part_number"])
                    batch = {k: t.get(k) for k in ("vehicles_fitted", "vehicles_failed", "failure_rate", "relative_risk")}
                except Exception:  # a batch with no peers or ambiguous parts: the trace still stands without it
                    batch = None
        out = {
            "claim_number": key, "vehicle": claim.get("vehicle_id"), "model": history.get("model"), "part_number": pn,
            "component": found.get("component"), "trace_status": found.get("status"), "supplier": found.get("supplier"),
            "supplier_code": found.get("supplier_code"), "batch_code": found.get("batch_code"),
            "serial_number": found.get("serial_number"), "fitted_on": found.get("fitted_on"), "batch": batch,
            "already_recovered": bool(dup.get("already_recovered")), "earlier_recoveries": dup.get("matches", []),
            "contract": None, "recommendation": None,
        }
        self._recovery[key] = {"steps": steps, "trace": out}
        self.draft.recovery, self.draft.claim_number = out, key
        await self._notify()
        nxt = ("Say the supplier, batch and batch failure rate, then call check_supplier_contract."
               if found.get("status") == "FOUND" else "The part could not be traced to a supplier; check_supplier_contract will say why.")
        return {**out, "next_step": nxt}

    async def check_supplier_contract(self, claim_number: str) -> dict:
        from app.recovery.agent import _summary

        key = (claim_number or "").strip().upper()
        work = self._recovery.get(key)
        if work is None:
            return {"error": f"Trace the supplier for {key} first (trace_supplier)."}
        trace = work["trace"]
        async with session_factory()() as db:
            c = await self._reimbursed(db, key)
            if isinstance(c, str):
                return {"error": c}
            pn = trace["part_number"]
            contract = await RecoveryTools(db).check_supplier_contract(key, pn) if pn else {"status": "UNKNOWN_PART"}
        work["steps"] = [s for s in work["steps"] if s["tool"] != "check_supplier_contract"]
        work["steps"].append({"stage": "Contract check", "tool": "check_supplier_contract", "args": {"claim_id": key, "part_number": pn},
                              "result": contract, "summary": _summary("check_supplier_contract", contract),
                              "tool_ms": 0, "model_ms": 0, "tokens": 0})
        st = contract.get("status")
        if trace["already_recovered"]:
            decision, reason = "NO_RECOVERY", "DUPLICATE_CLAIM"
        elif st == "COVERED":
            decision, reason = "RECOVER", "COVERED_IN_WINDOW"
        elif st == "OUTSIDE_WINDOW":
            decision, reason = "NO_RECOVERY", "OUTSIDE_WARRANTY_WINDOW"
        elif st == "EXCLUDED_CAUSE":
            decision, reason = "NO_RECOVERY", "NOT_SUPPLIER_FAULT"
        elif st == "IN_HOUSE_PART":
            decision, reason = "NO_RECOVERY", "IN_HOUSE_PART"
        elif st == "NO_CONTRACT":
            decision, reason = "NEEDS_INFO", "NO_CONTRACT"
        else:
            decision, reason = "NEEDS_INFO", "PART_NOT_IDENTIFIED"
        amount = contract.get("amount_owed") if decision == "RECOVER" else None
        if decision == "RECOVER":
            why = (f"{contract['component']} from {contract['supplier']} failed after {contract['months_in_service']} months, inside "
                   f"contract {contract['contract_number']} ({contract['coverage_months']} months / {contract['coverage_km']:,} km); "
                   f"owed Rs {amount:,.0f}.")
        else:
            why = REASON_TEXT[reason] + (f": {'; '.join(contract['reasons'])}" if contract.get("reasons") else "") + "."
        rec = {"decision": decision, "reason_code": reason, "reason_text": REASON_TEXT[reason], "amount": amount,
               "part_number": contract.get("part_number") or pn, "supplier": contract.get("supplier") or trace["supplier"],
               "explanation": why}
        work["recommendation"] = rec
        trace = {**trace, "contract": {k: contract.get(k) for k in (
            "status", "contract_number", "coverage_months", "coverage_km", "window_end", "months_in_service", "part_recovery_pct",
            "labour_recovery_pct", "part_amount", "labour_amount", "amount_owed", "submit_by", "reasons")}, "recommendation": rec}
        work["trace"] = trace
        self.draft.recovery = trace
        await self._notify()
        return {"claim_number": key, **trace["contract"], "recommendation": rec,
                "next_step": "Say the contract result and the recommendation, then ask the manager: recover, no recovery, or ask the dealership."}

    async def prepare_recovery_decision(self, claim_number: str, decision: str, note: str | None = None) -> dict:
        key = (claim_number or "").strip().upper()
        decision = (decision or "").strip().upper()
        note = (note or "").strip() or None
        if decision not in RECOVERY_DECISIONS:
            return {"ready": False, "error": f"Decision must be one of {', '.join(RECOVERY_DECISIONS)}."}
        rec = (self._recovery.get(key) or {}).get("recommendation")
        if rec is None:
            return {"ready": False, "error": f"Check the supplier contract for {key} first (trace_supplier, then check_supplier_contract)."}
        if decision == "RECOVER" and rec["decision"] != "RECOVER":
            return {"ready": False, "error": f"The contract check does not support recovery: {rec['reason_text']}."}
        if decision == "NEEDS_INFO" and not note:
            return {"ready": False, "error": "Say the question for the dealership."}
        if decision != rec["decision"] and not note:
            return {"ready": False, "error": f"The check recommends {rec['decision']}. Say why you decide {decision}."}
        script = {
            "RECOVER": f"Recover Rs {rec['amount']:,.0f} from {rec['supplier']} for {key}, and send the recovery to the supplier now. Correct?",
            "NO_RECOVERY": f"No recovery from the supplier on {key}: {note or rec['reason_text']}. Correct?",
            "NEEDS_INFO": f"Hold the recovery on {key} and ask the dealership: {note}. Correct?",
        }[decision]
        return await self._open_readback("RECOVERY", {"claim_number": key, "action": decision, "note": note,
                                                      "amount": rec["amount"], "supplier": rec["supplier"]}, script)

    # ------------------------------------------------------------------ read-back, confirm, save
    async def _open_readback(self, kind: str, data: dict, script: str) -> dict:
        token = secrets.token_hex(4)
        self._pending = {"kind": kind, "data": data, "token": token}
        d = self.draft
        d.decision = {"kind": kind, **data}
        d.status, d.action, d.readback_token, d.readback_script = "AWAITING_CONFIRMATION", kind, token, script
        d.turns_at_readback, d.ui_confirmed = d.mechanic_turns, False
        await self._notify()
        return {"ready": True, "readback_token": token, "readback_script": script,
                "next_step": "Read the script back and wait for an explicit yes. Then call confirm_pending with this token."}

    def _reset_pending(self) -> None:
        self._pending = None
        d = self.draft
        d.status, d.readback_token, d.readback_script, d.turns_at_readback, d.ui_confirmed = "COLLECTING", None, None, None, False

    async def confirm_pending(self, readback_token: str, confirmed: bool) -> dict:
        p, d = self._pending, self.draft
        blocked = None
        if p is None or d.status != "AWAITING_CONFIRMATION":
            blocked = "Nothing is waiting for confirmation. Prepare the decision first."
        elif readback_token != p["token"]:
            blocked = "Read-back token does not match the latest read-back. Read it back again."
        elif not confirmed:
            blocked = "The manager has not confirmed. Ask them to confirm or correct."
        elif not (d.ui_confirmed or (d.turns_at_readback is not None and d.mechanic_turns > d.turns_at_readback)):
            blocked = "The manager has not answered the read-back yet. Wait for their spoken yes."
        if blocked:
            await record_event(EventType.SUBMISSION_BLOCKED, EventActor.AGENT, f"Manufacturer write blocked: {blocked}",
                               voice_session_id=self.voice_session_id)
            return {"saved": False, "error": blocked}
        data = p["data"]
        try:
            result = await (self._save_claim(data) if p["kind"] == "CLAIM" else self._save_recovery(data))
        except (ChainError, LookupError, ValueError) as exc:
            self._reset_pending()
            await self._notify()
            return {"saved": False, "error": str(getattr(exc, "detail", exc))}
        say = result.pop("say")
        self._reset_pending()
        d.status = "SUBMITTED"
        d.history.append(result)
        await self._notify()
        return {"saved": True, **result, "confirmation_script": say}

    async def _save_claim(self, data: dict) -> dict:
        key, action = data["claim_number"], data["action"]
        async with session_factory()() as db:
            claim = await manufacturer_action(db, key, action, self.user_name, data["note"])
        if self.draft.claim and self.draft.claim["claim_number"] == key:
            self.draft.claim = {**self.draft.claim, "stage": claim.stage, "recommendation": None}
        say = {
            "APPROVE": f"{key} approved. Rs {data['amount']:,.0f} reimbursed to {data['dealership']}. Next, supplier recovery: shall I trace the supplier?",
            "REJECT": f"{key} rejected. The dealership sees the reason.",
            "ASK_DEALER": f"The question is with {data['dealership']}. The claim comes back here with their answer.",
        }[action]
        return {"kind": "CLAIM_DECISION", "claim_number": key, "action": action, "stage": claim.stage, "say": say}

    async def _save_recovery(self, data: dict) -> dict:
        from app.recovery.agent import RecoveryAgent, review_decision

        key, choice, note = data["claim_number"], data["action"], data["note"]
        work = self._recovery[key]
        rec = work["recommendation"]
        async with session_factory()() as db:
            c = await self._reimbursed(db, key)
            if isinstance(c, str):
                raise ValueError(c)
            row = RecoveryDecision(
                claim_ref=key, claim_id=c.id, planner="voice", status="DONE", steps=work["steps"],
                decision=rec["decision"], reason_code=rec["reason_code"], part_number=rec["part_number"], supplier_name=rec["supplier"],
                amount=Decimal(str(rec["amount"])) if rec["amount"] is not None else None, explanation=rec["explanation"],
                grounding_errors=[])
            db.add(row)
            await db.flush()
            if rec["decision"] == "RECOVER":
                row.recovery_id = await RecoveryAgent._draft_recovery(db, c.id, rec["part_number"])
            await db.commit()
            decision_id, claim_id = row.id, c.id
        await record_event(EventType.RECOVERY_DECIDED, EventActor.MANUFACTURER, f"{key}: {rec['decision']} ({rec['reason_code']}) checked by voice",
                           claim_id=claim_id, voice_session_id=self.voice_session_id,
                           payload={"stage": "Decision", "decision_id": str(decision_id)})
        out = await review_decision(decision_id, "CONFIRM" if choice == rec["decision"] else "OVERRIDE", self.user_name, note)
        recovery_number = None
        if choice == "RECOVER":
            async with session_factory()() as db:
                recovery_number = (await db.execute(select(SupplierRecovery.recovery_number).where(
                    SupplierRecovery.claim_id == claim_id))).scalar_one_or_none()
        if choice == "NEEDS_INFO":
            async with session_factory()() as db:
                await manufacturer_action(db, key, "ASK_DEALER", self.user_name, note)
        say = {
            "RECOVER": f"Recovery {recovery_number or ''} of Rs {data['amount']:,.0f} is sent to {data['supplier']}.",
            "NO_RECOVERY": f"Recorded: no supplier recovery on {key}.",
            "NEEDS_INFO": f"The recovery on {key} is on hold; the question is with the dealership.",
        }[choice]
        self.draft.recovery = {**(self.draft.recovery or {}), "done": choice}
        return {"kind": "RECOVERY_DECISION", "claim_number": key, "action": choice, "amount": data["amount"],
                "supplier": data["supplier"], "recovery_number": recovery_number, "review": out["review_status"], "say": say}

    async def discard_draft(self, reason: str | None = None) -> dict:
        self._reset_pending()
        self.draft.decision = None
        await self._notify()
        return {"discarded": True}


async def supplier_rows(supplier: str | None = None) -> list[dict]:
    """Per supplier: claims on its parts, recoveries sent and waiting for its payment, paid, disputed.

    Shared by the agent, the manufacturer dashboard and the dealers & suppliers page, so all show the same numbers."""
    async with session_factory()() as db:
        sups = (await db.execute(select(Supplier).order_by(Supplier.code))).scalars().all()
        if supplier:
            key = supplier.strip().lower()
            sups = [s for s in sups if key in s.name.lower() or key in s.code.lower()]
        ids = [s.id for s in sups]
        claims = (await db.execute(select(WarrantyClaim.supplier_id, func.count(), func.coalesce(func.sum(WarrantyClaim.claim_amount), 0))
                                   .where(WarrantyClaim.supplier_id.in_(ids)).group_by(WarrantyClaim.supplier_id))).all()
        recs = (await db.execute(select(SupplierRecovery.supplier_id, SupplierRecovery.status, func.count(),
                                        func.coalesce(func.sum(SupplierRecovery.recoverable_amount), 0))
                                 .where(SupplierRecovery.supplier_id.in_(ids))
                                 .group_by(SupplierRecovery.supplier_id, SupplierRecovery.status))).all()
        contracts = (await db.execute(select(SupplierContract).where(SupplierContract.supplier_id.in_(ids)))).scalars().all()
    cl = {r[0]: (r[1], _money(r[2])) for r in claims}
    rows = []
    for s in sups:
        by = {r[1]: (r[2], _money(r[3])) for r in recs if r[0] == s.id}
        owed, paid, disputed = (by.get(k, (0, 0.0)) for k in ("SUBMITTED_TO_SUPPLIER", "RECOVERED", "DISPUTED"))
        rows.append({
            "supplier": s.name, "code": s.code, "contact_email": s.contact_email,
            "claims": cl.get(s.id, (0, 0))[0], "claim_cost": cl.get(s.id, (0, 0.0))[1],
            "owed": owed[1], "owed_count": owed[0],  # sent to the supplier, waiting for its payment
            "paid": paid[1], "paid_count": paid[0],  # the supplier accepted and paid
            "disputed": disputed[1], "disputed_count": disputed[0],
            "recovered": owed[1] + paid[1],  # everything sent for recovery
            "recovery_pending": by.get("PENDING_APPROVAL", (0, 0.0))[1],
            "contracts": [f"{c.part_category}: {c.coverage_months} months / {c.coverage_km:,} km, parts {c.part_recovery_pct}%, "
                          f"labour {c.labour_recovery_pct}%" for c in contracts if c.supplier_id == s.id],
        })
    # Only real suppliers with claims or recoveries: the in-house plant owes nothing to recover.
    rows = [r for r in rows if r["code"] != "IN-HOUSE" and (r["claims"] or r["recovered"] or r["paid"] or r["disputed_count"]
                                                           or r["recovery_pending"] or supplier)]
    rows.sort(key=lambda r: (-(r["owed"] + r["paid"]), -r["claim_cost"]))
    return rows


async def dealership_rows(code_or_name: str | None = None) -> list[dict]:
    """Per dealership: stock, sales, claims by stage, amounts. Shared by the agent and the dealerships API."""
    async with session_factory()() as db:
        dealers = (await db.execute(select(Dealership).order_by(Dealership.code))).scalars().all()
        if code_or_name:
            key = code_or_name.strip().lower()
            dealers = [d for d in dealers if key in d.name.lower() or key in d.code.lower() or key in d.city.lower()]
        veh = (await db.execute(select(Vehicle.dealership_id, Vehicle.sale_date.is_(None), func.count())
                                .group_by(Vehicle.dealership_id, Vehicle.sale_date.is_(None)))).all()
        cl = (await db.execute(select(WarrantyClaim.dealership_id, WarrantyClaim.stage, func.count(),
                                      func.coalesce(func.sum(WarrantyClaim.claim_amount), 0),
                                      func.coalesce(func.sum(WarrantyClaim.reimbursed_amount), 0))
                               .group_by(WarrantyClaim.dealership_id, WarrantyClaim.stage))).all()
    rows = []
    for d in dealers:
        stages = {r[1]: {"claims": r[2], "amount": _money(r[3])} for r in cl if r[0] == d.id}
        rows.append({
            "code": d.code, "name": d.name, "city": d.city, "contact_name": d.contact_name, "phone": d.phone,
            "in_stock": sum(r[2] for r in veh if r[0] == d.id and r[1]),
            "sold": sum(r[2] for r in veh if r[0] == d.id and not r[1]),
            "claims": sum(v["claims"] for v in stages.values()),
            "waiting_for_manufacturer": stages.get(ClaimStage.WITH_MANUFACTURER.value, {}).get("claims", 0),
            "waiting_on_dealer": sum(stages.get(s, {}).get("claims", 0) for s in WAITING_ON_DEALER),
            "reimbursed": sum(_money(r[4]) for r in cl if r[0] == d.id),
            "customer_pay": stages.get(ClaimStage.CUSTOMER_PAY.value, {}).get("claims", 0),
            "by_stage": stages,
        })
    return rows
