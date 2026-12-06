"""Supplier recovery agent: claim intake -> vehicle history -> find supplier -> contract check -> decision -> human.

The planner (Gemini, or the deterministic RulePlanner) picks each step; the tools do the exact work; the
grounding check verifies every value in the decision against tool results from the same run. Every decision
is persisted with its full step trace and waits for a person to review it.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from decimal import Decimal

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.core.config import Settings, get_settings, gemini_configured
from app.db.base import utcnow
from app.db.session import session_factory
from app.models import RecoveryDecision, SupplierRecovery, WarrantyClaim
from app.models.enums import ClaimStatus, EventActor, EventType
from app.recovery.planners import Call, GeminiPlanner, RulePlanner
from app.recovery.schema import REASON_TEXT, STAGES, Decision
from app.recovery.tools import RecoveryTools, _component
from app.services.audit_trail import record_event
from app.services.claim_adjudication import assess_recovery_for
from app.services.supplier_recovery import SupplierRecoveryWorkflow

logger = logging.getLogger(__name__)
MAX_DECISION_RETRIES = 2


def make_planner(settings: Settings, kind: str | None = None):
    kind = kind or settings.recovery_planner
    if kind == "gemini" and gemini_configured(settings):
        return GeminiPlanner(settings)
    return RulePlanner()


def check_grounding(decision: Decision, steps: list[dict]) -> list[str]:
    """Every value in the decision must be backed by a tool result from this run. Returns the problems."""
    by_tool: dict[str, list[dict]] = {}
    for s in steps:
        by_tool.setdefault(s["tool"], []).append(s)
    pn = (decision.part_number or "").strip().upper()
    contract = [s["result"] for s in by_tool.get("check_supplier_contract", [])
                if str(s["args"].get("part_number", "")).strip().upper() == pn]
    status = contract[-1].get("status") if contract else None
    errors: list[str] = []

    if decision.reason_code == "CLAIM_NOT_FOUND":
        if not any(s["result"].get("found") is False for s in by_tool.get("get_claim", [])):
            errors.append("CLAIM_NOT_FOUND but get_claim never returned found=false")
    elif decision.reason_code == "DUPLICATE_CLAIM":
        if not any(s["result"].get("already_recovered") for s in by_tool.get("check_recovery_history", [])):
            errors.append("DUPLICATE_CLAIM but no recovery history match was returned")
    elif decision.reason_code == "IN_HOUSE_PART":
        lookups = by_tool.get("find_supplier", []) + by_tool.get("check_supplier_contract", [])
        if not any(s["result"].get("status") == "IN_HOUSE_PART" for s in lookups):
            errors.append("IN_HOUSE_PART but no tool returned IN_HOUSE_PART")
    elif decision.reason_code == "NOT_SUPPLIER_FAULT":
        if not any(s["result"].get("found") for s in by_tool.get("get_claim", [])):
            errors.append("NOT_SUPPLIER_FAULT but the claim was never loaded")
    else:
        required = {"COVERED_IN_WINDOW": {"COVERED"}, "OUTSIDE_WARRANTY_WINDOW": {"OUTSIDE_WINDOW"},
                    "NO_CONTRACT": {"NO_CONTRACT"}}.get(decision.reason_code)
        if required and status not in required:
            errors.append(f"{decision.reason_code} needs contract status {sorted(required)}, tool returned {status}")

    if decision.decision == "RECOVER" and status == "COVERED":
        if decision.amount is None or abs(float(decision.amount) - float(contract[-1]["amount_owed"])) > 0.005:
            errors.append(f"amount {decision.amount} != amount_owed {contract[-1]['amount_owed']}")
        if decision.supplier != contract[-1]["supplier"]:
            errors.append(f"supplier {decision.supplier!r} != tool supplier {contract[-1]['supplier']!r}")
    if decision.supplier:
        lookups = by_tool.get("find_supplier", []) + by_tool.get("check_supplier_contract", [])
        if not any(s["result"].get("supplier") == decision.supplier for s in lookups):
            errors.append(f"supplier {decision.supplier!r} does not appear in any tool result")
    return errors


def _summary(tool: str, result: dict) -> str:
    """One line for the live feed."""
    if tool == "get_claim":
        if not result.get("found"):
            return "Claim not found"
        return f"Vehicle {result['vehicle_id']} · part {result.get('part_number') or 'missing'} · failed {result['failure_date']}"
    if tool == "get_vehicle_history":
        if not result.get("found"):
            return "Vehicle not found"
        return f"{result['model']}, sold {result['sale_date']} · {len(result['build_record'])} parts on build record"
    if tool == "check_recovery_history":
        return "Already recovered" if result.get("already_recovered") else "No earlier recovery for this repair"
    if tool == "find_supplier":
        if result.get("status") == "FOUND":
            return f"{result['component']} {result['part_number']} · {result['supplier']} · batch {result['batch_code']}"
        return result.get("status", "")
    if tool == "check_supplier_contract":
        if result.get("status") == "COVERED":
            return f"Inside window (ends {result['window_end']}) · owed ₹{result['amount_owed']:,.0f}"
        return result.get("status", "")
    return ""


class RecoveryAgent:
    def __init__(self, settings: Settings | None = None, planner_kind: str | None = None) -> None:
        self.settings = settings or get_settings()
        self.planner_kind = planner_kind

    def _cost(self, in_tok: int, out_tok: int, planner_name: str) -> float:
        if planner_name == "rules":
            return 0.0
        s = self.settings
        return float((Decimal(in_tok) * s.gemini_flash_input_cost_per_mtok + Decimal(out_tok) * s.gemini_flash_output_cost_per_mtok) / Decimal(1_000_000))

    async def run(self, claim_ref: str) -> dict:
        claim_ref = claim_ref.strip().upper()
        planner = make_planner(self.settings, self.planner_kind)
        start = time.perf_counter()
        async with session_factory()() as db:
            claim = (await db.execute(select(WarrantyClaim).where(WarrantyClaim.claim_number == claim_ref))).scalar_one_or_none()
            row = RecoveryDecision(claim_ref=claim_ref, claim_id=claim.id if claim else None, planner=planner.name, steps=[])
            db.add(row)
            await db.commit()
            decision_id = str(row.id)
            claim_uuid = claim.id if claim else None
        base = {"decision_id": decision_id, "claim_ref": claim_ref, "planner": planner.name}
        await record_event(EventType.RECOVERY_AGENT_STARTED, EventActor.AGENT, f"Recovery agent started on {claim_ref}",
                           claim_id=claim_uuid, payload={**base, "stage": "Claim intake"})

        steps: list[dict] = []
        totals = {"calls": 0, "in": 0, "out": 0}
        decision: Decision | None = None
        grounding: list[str] = []
        error: str | None = None
        retries = 0
        planner.start(claim_ref)
        try:
            async with session_factory()() as db:
                tools = RecoveryTools(db)
                while totals["calls"] < self.settings.recovery_max_model_calls:
                    turn = await planner.next_turn()
                    totals["calls"] += 1
                    totals["in"] += turn.input_tokens
                    totals["out"] += turn.output_tokens
                    if not turn.calls:
                        planner.nudge("Call one of the tools. Finish with submit_decision.")
                        continue
                    results: list[tuple[Call, dict]] = []
                    for call in turn.calls:
                        if call.name == "submit_decision":
                            try:
                                candidate = Decision(**{**call.args, "claim_id": call.args.get("claim_id") or claim_ref})
                            except ValidationError as exc:
                                retries += 1
                                results.append((call, {"accepted": False, "error": str(exc.errors()[0]["msg"])}))
                                continue
                            problems = check_grounding(candidate, steps)
                            if problems and retries < MAX_DECISION_RETRIES:
                                retries += 1
                                results.append((call, {"accepted": False, "error": "Not backed by tool results: " + "; ".join(problems)}))
                                continue
                            decision, grounding = candidate, problems
                            steps.append(self._step("submit_decision", call.args, {"accepted": True}, turn, 0))
                            break
                        t0 = time.perf_counter()
                        fn = getattr(tools, call.name, None)
                        try:
                            result = await fn(**call.args) if fn else {"error": f"unknown tool {call.name}"}
                        except TypeError as exc:
                            result = {"error": f"bad arguments: {exc}"}
                        latency = round((time.perf_counter() - t0) * 1000)
                        await db.rollback()  # tools only read; release the transaction before audit writes
                        step = self._step(call.name, call.args, result, turn, latency)
                        steps.append(step)
                        results.append((call, result))
                        await record_event(EventType.RECOVERY_STAGE, EventActor.AGENT, f"{step['stage']}: {step['summary']}",
                                           claim_id=claim_uuid, tool_name=call.name, latency_ms=latency,
                                           payload={**base, "stage": step["stage"], "tool": call.name, "summary": step["summary"]})
                    if decision is not None:
                        break
                    if retries > MAX_DECISION_RETRIES:
                        error = "The agent could not produce a valid decision"
                        break
                    planner.observe(results)
                else:
                    error = "Stopped at the model-call limit before a decision"
        except Exception as exc:  # the agent must never take the API down
            logger.exception("Recovery agent failed on %s", claim_ref)
            error = f"{type(exc).__name__}: {exc}"

        latency_ms = round((time.perf_counter() - start) * 1000)
        model_calls = totals["calls"] if planner.name != "rules" else 0
        out = await self._finish(decision_id, decision, grounding, steps, error, planner.name, model_calls,
                                 totals["in"], totals["out"], latency_ms)
        await record_event(
            EventType.RECOVERY_DECIDED, EventActor.AGENT,
            (f"{claim_ref}: {decision.decision} ({decision.reason_code})" if decision else f"{claim_ref}: no decision ({error})"),
            claim_id=claim_uuid, latency_ms=latency_ms,
            payload={**base, "stage": "Human review", "decision": out},
        )
        return out

    @staticmethod
    def _step(tool: str, args: dict, result: dict, turn, latency: int) -> dict:
        return {
            "stage": STAGES.get(tool, tool),
            "tool": tool,
            "args": args,
            "result": result,
            "summary": _summary(tool, result) if tool != "submit_decision" else "",
            "tool_ms": latency,
            "model_ms": turn.latency_ms,
            "tokens": turn.input_tokens + turn.output_tokens,
        }

    async def _finish(self, decision_id, decision, grounding, steps, error, planner_name, calls, in_tok, out_tok, latency_ms) -> dict:
        async with session_factory()() as db:
            row = await db.get(RecoveryDecision, uuid.UUID(decision_id))
            row.steps = steps
            row.model_calls = calls
            row.input_tokens = in_tok
            row.output_tokens = out_tok
            row.cost_usd = self._cost(in_tok, out_tok, planner_name)
            row.latency_ms = latency_ms
            row.error = error
            row.status = "DONE" if decision else "FAILED"
            if decision:
                row.decision = decision.decision
                row.reason_code = decision.reason_code
                row.part_number = decision.part_number
                row.supplier_name = decision.supplier
                row.amount = Decimal(str(decision.amount)) if decision.amount is not None else None
                row.explanation = decision.explanation
                row.grounding_errors = grounding
                if decision.decision == "RECOVER" and not grounding and row.claim_id:
                    row.recovery_id = await self._draft_recovery(db, row.claim_id, decision.part_number)
            await db.commit()
            return decision_out(row)

    @staticmethod
    async def _draft_recovery(db, claim_id, part_number: str | None):
        """Draft the supplier recovery (pending human approval). Nothing is sent to the supplier here."""
        claim = (await db.execute(
            select(WarrantyClaim).where(WarrantyClaim.id == claim_id)
            .options(selectinload(WarrantyClaim.recovery), selectinload(WarrantyClaim.part))
        )).scalar_one()
        if claim.recovery is not None:
            return claim.recovery.id
        if claim.status != ClaimStatus.FILED.value or not part_number:
            return None
        component = await _component(db, claim.vehicle_id, part_number)
        if component is None:
            return None
        # Enrich a messy dealer claim with the part the agent identified.
        claim.component_id, claim.part_id = component.id, component.part_id
        claim.supplier_id, claim.batch_code = component.supplier_id, component.batch_code
        await db.flush()
        contract, assessment = await assess_recovery_for(
            db, component=component, part=component.part, repair_date=claim.repair_date,
            odometer_km=claim.odometer_km, cause_category=claim.cause_category,
            part_cost=claim.part_cost, labour_cost=claim.labour_cost,
        )
        created = await SupplierRecoveryWorkflow.initiate(
            db, claim=claim, contract=contract, assessment=assessment, supplier_name=component.supplier.name)
        return created[0].id if created else None


def decision_out(row: RecoveryDecision) -> dict:
    return {
        "id": str(row.id),
        "claim_id": row.claim_ref,
        "status": row.status,
        "decision": row.decision,
        "reason_code": row.reason_code,
        "reason_text": REASON_TEXT.get(row.reason_code or "", None),
        "part_number": row.part_number,
        "supplier": row.supplier_name,
        "amount": float(row.amount) if row.amount is not None else None,
        "explanation": row.explanation,
        "grounding_errors": row.grounding_errors or [],
        "steps": row.steps or [],
        "planner": row.planner,
        "model_calls": row.model_calls,
        "tokens": (row.input_tokens or 0) + (row.output_tokens or 0),
        "cost_usd": row.cost_usd,
        "cost_inr": round((row.cost_usd or 0) * float(get_settings().usd_to_inr), 3),
        "latency_ms": row.latency_ms,
        "error": row.error,
        "review_status": row.review_status,
        "reviewed_by": row.reviewed_by,
        "review_note": row.review_note,
        "reviewed_at": row.reviewed_at.isoformat() if row.reviewed_at else None,
        "recovery_id": str(row.recovery_id) if row.recovery_id else None,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


# ---------------------------------------------------------------- background hand-off
_tasks: set[asyncio.Task] = set()


def schedule_recovery(claim_number: str, planner_kind: str | None = None) -> None:
    """Hand a filed claim to the recovery agent in the background (the voice session is not kept waiting)."""
    settings = get_settings()
    if not settings.recovery_auto_run:
        return
    task = asyncio.get_running_loop().create_task(RecoveryAgent(settings, planner_kind).run(claim_number))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def review_decision(decision_id, action: str, reviewer: str, note: str | None = None) -> dict:
    """Human review. CONFIRM on RECOVER approves sending the recovery to the supplier; OVERRIDE rejects it."""
    from app.models.enums import ApprovalDecision, ApprovalStatus
    from app.models import ApprovalRequest
    from app.services.manager_approval import ManagerApprovalWorkflow

    async with session_factory()() as db:
        row = await db.get(RecoveryDecision, uuid.UUID(str(decision_id)))
        if row is None:
            raise LookupError("Decision not found")
        if row.review_status != "PENDING":
            raise ValueError(f"Decision already {row.review_status.lower()}")
        approval_id = None
        if row.decision == "RECOVER" and row.recovery_id:
            approval_id = (await db.execute(
                select(ApprovalRequest.id).where(ApprovalRequest.recovery_id == row.recovery_id,
                                                 ApprovalRequest.status == ApprovalStatus.PENDING.value)
            )).scalar_one_or_none()
        row.review_status = "CONFIRMED" if action == "CONFIRM" else "OVERRIDDEN"
        row.reviewed_by, row.review_note, row.reviewed_at = reviewer, note, utcnow()
        claim_id = row.claim_id
        await db.commit()
    if approval_id:
        async with session_factory()() as db:
            await ManagerApprovalWorkflow.decide(
                db, approval_id, ApprovalDecision.APPROVE if action == "CONFIRM" else ApprovalDecision.REJECT,
                reviewer, note)
    async with session_factory()() as db:
        row = await db.get(RecoveryDecision, uuid.UUID(str(decision_id)))
        out = decision_out(row)
    await record_event(EventType.RECOVERY_REVIEWED, EventActor.MANAGER,
                       f"{out['claim_id']}: {out['decision']} {out['review_status'].lower()} by {reviewer}",
                       claim_id=claim_id, payload={"decision_id": out["id"], "stage": "Human review", "decision": out})
    return out
