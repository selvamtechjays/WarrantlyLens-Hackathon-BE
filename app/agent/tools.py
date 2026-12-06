"""Agent tool layer: function declarations exposed to Gemini and the dispatcher that executes them.

Design rule: the model understands and converses; every value it repeats (vehicle, part number,
supplier, batch, amounts, claim numbers) comes from these tools.
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Any

from app.models.enums import CauseCategory, EventActor, EventType, RepairAction
from app.services.audit_trail import record_event

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict | None = None

    def declaration(self) -> dict:
        decl: dict[str, Any] = {"name": self.name, "description": self.description}
        if self.parameters:
            decl["parameters"] = self.parameters
        return decl


TOOL_SPECS: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="capture_claim_details",
        description=(
            "Record claim details heard from the mechanic into the claim draft. Call it every time the mechanic "
            "provides or corrects any detail; the latest value always replaces the earlier one (e.g. '42,000 no "
            "43,000' -> odometer_km=43000). Send only fields that were mentioned. Returns resolved vehicle/part/"
            "supplier/batch from build records, issues to clarify, and missing mandatory fields. When the draft "
            "is complete it also validates all rules and returns the read-back (script + token) under 'readback'."
        ),
        parameters={
            "type": "OBJECT",
            "properties": {
                "vehicle_identifier": {"type": "STRING", "description": "Registration number or VIN as spoken, normalised to letters and digits, e.g. TN09AB1234."},
                "part_description": {"type": "STRING", "description": "Failed part in English, e.g. 'starter motor', 'clutch plate', 'alternator'."},
                "odometer_km": {"type": "INTEGER", "description": "Odometer reading in kilometres (final corrected value)."},
                "failure_description": {"type": "STRING", "description": "Cause of failure translated to concise English, e.g. 'worn out brushes'."},
                "cause_category": {"type": "STRING", "enum": [c.value for c in CauseCategory], "description": "Best classification of the failure cause."},
                "repair_action": {"type": "STRING", "enum": [a.value for a in RepairAction]},
                "spoken_language": {"type": "STRING", "description": "Language mix used by the mechanic, e.g. 'Tanglish', 'Hinglish', 'Tamil', 'Hindi', 'English'."},
                "extraction_confidence": {"type": "NUMBER", "description": "0.0-1.0 confidence that the captured details were heard correctly (noise, ambiguity)."},
                "part_evidence": {
                    "type": "ARRAY",
                    "description": "Answers to the supplier's part checks listed in part_checks.missing (e.g. battery voltage, seal intact).",
                    "items": {"type": "OBJECT", "properties": {
                        "item": {"type": "STRING", "description": "The check key from part_checks, e.g. battery_voltage."},
                        "value": {"type": "STRING", "description": "The mechanic's answer in concise English, e.g. '12.4 V', 'yes', 'solenoid'."},
                    }, "required": ["item", "value"]},
                },
            },
        },
    ),
    ToolSpec(
        name="lookup_vehicle_build_record",
        description="Look up a vehicle's build record: model, sale date, warranty plan and each fitted part with its supplier and batch.",
        parameters={
            "type": "OBJECT",
            "properties": {
                "vehicle_identifier": {"type": "STRING", "description": "Registration number or VIN. Defaults to the one in the draft."},
                "part_description": {"type": "STRING", "description": "Optional part to trace to its supplier and batch."},
            },
        },
    ),
    ToolSpec(
        name="verify_customer_warranty",
        description="Check the customer warranty for the drafted vehicle and part (period, mileage, part exclusions). Rules run in code.",
    ),
    ToolSpec(
        name="detect_duplicate_claim",
        description="Check whether a claim for the same part on the same vehicle already exists within the duplicate window.",
    ),
    ToolSpec(
        name="evaluate_supplier_recovery",
        description="Evaluate the supplier contract for the failed part: whether cost is recoverable from the supplier, how much, and the submission deadline.",
    ),
    ToolSpec(
        name="prepare_claim_readback",
        description=(
            "Validate the complete draft (all rules) and produce the read-back script and token. Required before "
            "submission. Refuses when mandatory fields are missing and blocks duplicates."
        ),
        parameters={
            "type": "OBJECT",
            "properties": {
                "request_manager_override": {
                    "type": "BOOLEAN",
                    "description": "Only when the mechanic insists a detected duplicate is a genuine repeat failure; routes the claim to manager review.",
                }
            },
        },
    ),
    ToolSpec(
        name="submit_warranty_claim",
        description=(
            "File the warranty claim. Only call after reading back the claim and hearing the mechanic explicitly "
            "confirm it in this conversation. Automatically routes exceptions to manager review and initiates "
            "supplier recovery pending manager approval."
        ),
        parameters={
            "type": "OBJECT",
            "properties": {
                "readback_token": {"type": "STRING", "description": "Token returned by the latest prepare_claim_readback."},
                "mechanic_confirmed": {"type": "BOOLEAN", "description": "True only if the mechanic explicitly said yes to the read-back."},
            },
            "required": ["readback_token", "mechanic_confirmed"],
        },
    ),
    ToolSpec(
        name="discard_claim_draft",
        description="Discard the current draft (mechanic cancels or wants to start over, or to begin the next claim after filing).",
        parameters={"type": "OBJECT", "properties": {"reason": {"type": "STRING"}}},
    ),
    ToolSpec(
        name="void_filed_claim",
        description=(
            "Undo: cancel a claim that was already filed in this session (mechanic says it was wrong, filed by mistake, "
            "or wants to cancel it). First call without mechanic_confirmed: returns a script asking the mechanic to "
            "confirm. Only after their explicit yes, call again with mechanic_confirmed=true. Also withdraws the pending "
            "supplier recovery. Allowed for the mechanic's own claims within 30 minutes of filing."
        ),
        parameters={
            "type": "OBJECT",
            "properties": {
                "reason": {"type": "STRING", "description": "Why the claim is being cancelled, in concise English."},
                "mechanic_confirmed": {"type": "BOOLEAN", "description": "True only after the mechanic said yes to the cancel read-back."},
                "claim_number": {"type": "STRING", "description": "Optional; defaults to the last claim filed in this session."},
            },
            "required": ["reason"],
        },
    ),
    ToolSpec(
        name="list_info_requests",
        description="Questions the showroom sent to this mechanic about claims they reported (need more information).",
        parameters={"type": "OBJECT", "properties": {}},
    ),
    ToolSpec(
        name="prepare_info_answer",
        description="Prepare the mechanic's answer to a showroom question. Returns a read-back script and token; nothing is sent yet.",
        parameters={"type": "OBJECT", "properties": {
            "claim_number": {"type": "STRING"},
            "answer": {"type": "STRING", "description": "The mechanic's answer in concise English."},
        }, "required": ["claim_number", "answer"]},
    ),
    ToolSpec(
        name="send_info_answer",
        description="Send the answer that was read back. Only after the mechanic explicitly said yes.",
        parameters={"type": "OBJECT", "properties": {
            "readback_token": {"type": "STRING"},
            "confirmed": {"type": "BOOLEAN"},
        }, "required": ["readback_token", "confirmed"]},
    ),
)

TOOL_NAMES = frozenset(spec.name for spec in TOOL_SPECS)

MANUFACTURER_TOOL_SPECS: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="review_dealer_claim",
        description=(
            "Verify a dealer claim: the checks (warranty cover, mileage, mechanic report, warranty analysis, repeat repair, "
            "showroom note), each passed or failed, the amount and a recommendation APPROVE / REJECT / ASK_DEALER. Without a "
            "number: the oldest claim waiting for verification, plus the waiting list."
        ),
        parameters={"type": "OBJECT", "properties": {"claim_number": {"type": "STRING", "description": "e.g. W-2041; omit for the next waiting claim."}}},
    ),
    ToolSpec(
        name="prepare_claim_decision",
        description=(
            "Prepare the manager's decision on a reviewed dealer claim: APPROVE (reimburse the dealer), REJECT (note = reason) "
            "or ASK_DEALER (note = the question). Returns a read-back script and token; nothing is saved until confirm_pending."
        ),
        parameters={"type": "OBJECT", "properties": {
            "claim_number": {"type": "STRING"},
            "action": {"type": "STRING", "enum": ["APPROVE", "REJECT", "ASK_DEALER"]},
            "note": {"type": "STRING"},
        }, "required": ["claim_number", "action"]},
    ),
    ToolSpec(
        name="trace_supplier",
        description=(
            "Supplier recovery step 1, on a reimbursed claim: trace the failed part through the vehicle's build record to its "
            "supplier, production batch and serial, the batch failure rate, and any earlier recovery for the same repair."
        ),
        parameters={"type": "OBJECT", "properties": {"claim_number": {"type": "STRING"}}, "required": ["claim_number"]},
    ),
    ToolSpec(
        name="check_supplier_contract",
        description=(
            "Supplier recovery step 2, after trace_supplier: check the supplier contract (coverage window, km, excluded causes, "
            "parts and labour recovery percentages) and return the amount owed and a recommendation RECOVER / NO_RECOVERY / NEEDS_INFO."
        ),
        parameters={"type": "OBJECT", "properties": {"claim_number": {"type": "STRING"}}, "required": ["claim_number"]},
    ),
    ToolSpec(
        name="prepare_recovery_decision",
        description=(
            "Supplier recovery step 3: prepare the manager's decision: RECOVER (send the recovery to the supplier; only when the "
            "contract check supports it), NO_RECOVERY, or NEEDS_INFO (note = the question for the dealership). A decision that "
            "differs from the recommendation needs a note. Returns a read-back script and token; nothing is sent until confirm_pending."
        ),
        parameters={"type": "OBJECT", "properties": {
            "claim_number": {"type": "STRING"},
            "decision": {"type": "STRING", "enum": ["RECOVER", "NO_RECOVERY", "NEEDS_INFO"]},
            "note": {"type": "STRING"},
        }, "required": ["claim_number", "decision"]},
    ),
    ToolSpec(
        name="confirm_pending",
        description="Save the claim decision or recovery decision that was read back. Only after the manager explicitly said yes.",
        parameters={"type": "OBJECT", "properties": {
            "readback_token": {"type": "STRING"},
            "confirmed": {"type": "BOOLEAN", "description": "True only if the manager explicitly confirmed."},
        }, "required": ["readback_token", "confirmed"]},
    ),
    ToolSpec(
        name="discard_draft",
        description="Drop the decision being prepared (the manager cancels or changes their mind).",
        parameters={"type": "OBJECT", "properties": {"reason": {"type": "STRING"}}},
    ),
    ToolSpec(name="component_catalog",
             description=("Every component fitted to our vehicles: part number, which supplier makes it, the supplier contract "
                          "(coverage, recovery %, evidence the mechanic must give), production batches with fitted and failed counts. "
                          "Filter by part or supplier."),
             parameters={"type": "OBJECT", "properties": {
                 "part": {"type": "STRING", "description": "Part name, e.g. starter motor."},
                 "supplier": {"type": "STRING", "description": "Supplier name or code."}}}),
    ToolSpec(name="claims_overview", description="Claims by stage and by dealership: waiting for the manufacturer, waiting on a dealership, reimbursed.",
             parameters={"type": "OBJECT", "properties": {}}),
    ToolSpec(name="claim_detail", description="One claim end to end: dealership, mechanic report, verdict, part, supplier, batch, questions, recovery.",
             parameters={"type": "OBJECT", "properties": {"claim_number": {"type": "STRING"}}, "required": ["claim_number"]}),
    ToolSpec(name="batch_risk", description="Production batches with failures, worst first; or one batch traced to every vehicle it is fitted to.",
             parameters={"type": "OBJECT", "properties": {
                 "part": {"type": "STRING", "description": "Part name, e.g. starter motor."},
                 "batch_code": {"type": "STRING", "description": "Batch code, e.g. B-17."}}}),
    ToolSpec(name="supplier_summary", description="Per supplier: claims, claim cost, recovered, pending recovery, contract terms.",
             parameters={"type": "OBJECT", "properties": {"supplier": {"type": "STRING"}}}),
    ToolSpec(name="dealership_summary", description="Per dealership: stock, sold, claims, waiting, reimbursed, customer-pay.",
             parameters={"type": "OBJECT", "properties": {"dealership": {"type": "STRING", "description": "Name, city or code."}}}),
)
MANUFACTURER_TOOL_NAMES = frozenset(spec.name for spec in MANUFACTURER_TOOL_SPECS)

# Showroom (service advisor) agent: sale records and job cards. Never creates build records.
SHOWROOM_TOOL_SPECS: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="list_stock",
        description=("Models available at this showroom: per model the count in stock, variants and colours, plus each stock car "
                     "(VIN). Optionally filter by model. Use it for 'what cars do we have', 'is the blue Aurora available'."),
        parameters={"type": "OBJECT", "properties": {
            "model": {"type": "STRING", "description": "Model name, e.g. Aurora Sedan, Vistara SUV, Comet Hatch."},
        }},
    ),
    ToolSpec(
        name="lookup_vehicle",
        description=(
            "Look up a vehicle by registration number, VIN or customer name: model, sold or not, customer, purchase date, "
            "warranty plan and expiry, open claim tickets and previous warranty claims. Call it as soon as the advisor names a vehicle."
        ),
        parameters={"type": "OBJECT", "properties": {
            "vehicle_identifier": {"type": "STRING", "description": "Registration (e.g. TN09AB1234), VIN, or the customer's name."},
        }, "required": ["vehicle_identifier"]},
    ),
    ToolSpec(
        name="capture_sale",
        description=(
            "Book a car for a customer: takes a stock car of the named model from this showroom (or the exact VIN), records "
            "the purchase in the vehicle history and starts the standard warranty. Registration is optional (it can follow). "
            "Returns a read-back script and token; nothing is saved until confirm_pending."
        ),
        parameters={"type": "OBJECT", "properties": {
            "customer_name": {"type": "STRING"},
            "model": {"type": "STRING", "description": "Model booked, e.g. Aurora Sedan."},
            "colour": {"type": "STRING", "description": "Preferred colour, if the advisor said one."},
            "vin": {"type": "STRING", "description": "Only if the advisor named a specific stock car."},
            "registration_number": {"type": "STRING", "description": "Newly assigned registration, if known."},
            "customer_phone": {"type": "STRING"},
            "sale_date": {"type": "STRING", "description": "ISO date; omit for today."},
        }, "required": ["customer_name"]},
    ),
    ToolSpec(
        name="capture_job_card",
        description=(
            "Open a claim ticket (job card) for a sold vehicle with the customer's problem, so the mechanic inspects it and "
            "reports the failure. Checks the vehicle history and blocks a second open ticket. Returns a read-back script and "
            "token; nothing is saved until confirm_pending."
        ),
        parameters={"type": "OBJECT", "properties": {
            "vehicle_identifier": {"type": "STRING", "description": "Registration, VIN or customer name."},
            "complaint": {"type": "STRING", "description": "Customer's problem in concise English, e.g. 'starter not cranking, clicking sound'."},
            "odometer_km": {"type": "INTEGER"},
            "customer_phone": {"type": "STRING"},
        }, "required": ["vehicle_identifier", "complaint"]},
    ),
    ToolSpec(
        name="review_ticket",
        description=(
            "Read a claim ticket: the mechanic's failure report, and the analysis against the manufacturer's warranty terms: "
            "WARRANTY (free, eligible to submit to the manufacturer), CUSTOMER_PAY (not covered) or NEED_INFO (ask the mechanic), "
            "with the reasons, the stage, and any questions and answers so far. Without a number: what is waiting for the showroom."
        ),
        parameters={"type": "OBJECT", "properties": {
            "ticket_ref": {"type": "STRING", "description": "Claim number (W-2041) or job card number (J-3003). Omit for the oldest ticket waiting for the showroom."},
        }},
    ),
    ToolSpec(
        name="prepare_ticket_action",
        description=(
            "Prepare the showroom's decision on a reported ticket: SUBMIT to the manufacturer for reimbursement (only when "
            "covered), CUSTOMER_PAY (paid repair), ASK_MECHANIC (note = the question), or ANSWER the manufacturer's question "
            "(note = the answer). Returns a read-back script and token; nothing is sent until confirm_pending."
        ),
        parameters={"type": "OBJECT", "properties": {
            "ticket_ref": {"type": "STRING"},
            "action": {"type": "STRING", "enum": ["SUBMIT", "CUSTOMER_PAY", "ASK_MECHANIC", "ANSWER"]},
            "note": {"type": "STRING"},
        }, "required": ["ticket_ref", "action"]},
    ),
    ToolSpec(
        name="ask_mechanic",
        description=(
            "Send a clarification question about a reported ticket to the mechanic's workbench (e.g. 'was the starter "
            "replaced before?', 'check the battery voltage'). Works while the showroom is deciding or while answering the "
            "manufacturer. Returns a read-back script and token; nothing is sent until confirm_pending."
        ),
        parameters={"type": "OBJECT", "properties": {
            "ticket_ref": {"type": "STRING", "description": "Claim number (W-2041) or job card number (J-3003). Omit for the ticket being discussed."},
            "question": {"type": "STRING", "description": "The question for the mechanic, in concise English."},
        }, "required": ["question"]},
    ),
    ToolSpec(
        name="confirm_pending",
        description="Save the booking, claim ticket or ticket action that was read back. Only after the advisor explicitly said yes.",
        parameters={"type": "OBJECT", "properties": {
            "readback_token": {"type": "STRING"},
            "confirmed": {"type": "BOOLEAN", "description": "True only if the advisor explicitly confirmed."},
        }, "required": ["readback_token", "confirmed"]},
    ),
    ToolSpec(
        name="discard_draft",
        description="Discard what is being prepared (the advisor cancels or starts over).",
        parameters={"type": "OBJECT", "properties": {"reason": {"type": "STRING"}}},
    ),
)
SHOWROOM_TOOL_NAMES = frozenset(spec.name for spec in SHOWROOM_TOOL_SPECS)


def function_declarations(specs: tuple[ToolSpec, ...] = TOOL_SPECS) -> list[dict]:
    return [spec.declaration() for spec in specs]


_REF_ARGS = frozenset({"ticket_ref", "claim_number", "claim_id", "claim_ref", "job_number"})
_REF = re.compile(r"^\s*([WJ])\s*[- ]?\s*(\d{3,})\s*$", re.IGNORECASE)


def normalize_refs(args: dict) -> dict:
    """Speech transcribes 'W-2041' as 'W2041' or 'w 2041'; store numbers always carry the hyphen."""
    for key in _REF_ARGS & args.keys():
        m = _REF.match(str(args[key] or ""))
        if m:
            args[key] = f"{m.group(1).upper()}-{m.group(2)}"
    return args


class ToolExecutor:
    """Executes a tool call against the conversation's workflow, with timing and audit logging."""

    def __init__(self, workflow, tool_names: frozenset[str] = TOOL_NAMES) -> None:
        self.workflow = workflow
        self.tool_names = tool_names

    async def execute(self, name: str, args: dict | None) -> dict:
        args = normalize_refs(dict(args or {}))
        started = time.perf_counter()
        if name not in self.tool_names:
            result: dict = {"error": f"Unknown tool '{name}'"}
        else:
            handler = getattr(self.workflow, name)
            try:
                result = await handler(**args)
            except TypeError as exc:
                logger.warning("Bad arguments for %s: %s", name, exc)
                result = {"error": f"Invalid arguments for {name}: {exc}"}
            except Exception as exc:  # never crash the live conversation
                logger.exception("Tool %s failed", name)
                result = {"error": f"{name} failed: {exc.__class__.__name__}"}
        latency_ms = int((time.perf_counter() - started) * 1000)
        await record_event(
            EventType.TOOL_INVOKED,
            EventActor.AGENT,
            f"{name} ({latency_ms} ms){' - error' if 'error' in result else ''}",
            voice_session_id=self.workflow.voice_session_id,
            tool_name=name,
            latency_ms=latency_ms,
            payload={"arguments": args, "result": result},
        )
        # Ensure the payload sent back to Gemini is JSON-serialisable.
        return json.loads(json.dumps(result, default=str))
