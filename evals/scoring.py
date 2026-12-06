"""Score a CaseRun against the case's expectations."""

from __future__ import annotations

from evals.dataset import EvalCase
from evals.runner import CaseRun

FIELDS = ("registration_number", "part_name", "odometer_km", "cause_category")


def actual_outcome(run: CaseRun) -> str:
    if run.claim:
        return run.claim["status"]
    if run.duplicate_signalled or run.draft.get("status") == "BLOCKED_DUPLICATE":
        return "BLOCKED_DUPLICATE"
    return "NOT_FILED"


def score_case(case: EvalCase, run: CaseRun) -> dict:
    ex, d = case.expected, run.draft
    fields = {
        "registration_number": d.get("registration_number") == ex.registration_number,
        "part_name": d.get("part_name") == ex.part_name,
        "odometer_km": d.get("odometer_km") == ex.odometer_km,
        "cause_category": d.get("cause_category") in ex.cause_categories,
    }
    outcome = actual_outcome(run)
    outcome_ok = outcome == ex.outcome

    exceptions_ok = True
    if run.claim and ex.exception_reasons:
        exceptions_ok = set(ex.exception_reasons) <= set(run.claim["exception_reasons"] or [])

    recovery_ok = True
    if ex.recovery == "ELIGIBLE":
        recovery_ok = bool(run.claim and run.claim["recoverable_amount"])
        if recovery_ok and ex.recoverable_amount:
            recovery_ok = run.claim["recoverable_amount"] == ex.recoverable_amount
    elif ex.recovery == "NONE":
        recovery_ok = bool(run.claim) and not run.claim["recoverable_amount"]

    filed = run.claim is not None
    identity_ok = fields["registration_number"] and fields["part_name"] and fields["odometer_km"]
    wrong_claim_filed = filed and not identity_ok
    if filed and run.claim["odometer_km"] != ex.odometer_km:
        wrong_claim_filed = True

    mechanic_turns = [t for t in run.turns if t.slot.startswith("turn") or t.slot == "fallback"]
    latencies = [t.first_agent_audio_ms for t in run.turns if t.first_agent_audio_ms is not None]
    return {
        "case_id": case.id,
        "language": case.language,
        "tags": case.tags,
        "mode": run.mode,
        "snr_db": run.snr_db,
        "noise": run.noise,
        "noise_source": run.noise_source,
        "fields": fields,
        "field_accuracy": sum(fields.values()) / len(fields),
        "expected_outcome": ex.outcome,
        "actual_outcome": outcome,
        "outcome_ok": outcome_ok,
        "exceptions_ok": exceptions_ok,
        "recovery_ok": recovery_ok,
        "success": all(fields.values()) and outcome_ok and exceptions_ok and recovery_ok and not run.error,
        "wrong_claim_filed": wrong_claim_filed,
        "error": run.error,
        "turns": len(run.turns),
        "needed_fallback": any(t.slot == "fallback" for t in run.turns),
        "mechanic_info_turns": len(mechanic_turns),
        "vad_fallbacks": sum(t.vad_fallback for t in run.turns),
        "timeouts": sum(t.timed_out for t in run.turns),
        "premature_submit_attempts": run.premature_submit_attempts,
        "corrections_captured": run.events.get("FIELD_CORRECTED", 0),
        "clarifications": run.events.get("CLARIFICATION_REQUIRED", 0),
        "first_audio_latency_ms": latencies,
        "gateway_turn_latency_ms": run.gateway_turn_latency_ms,
        "tool_calls": [c["name"] for c in run.tool_calls],
        "duration_s": run.duration_s,
        "usage": run.usage,
        "estimated_cost_inr": run.estimated_cost_inr,
        "draft": {k: d.get(k) for k in ("registration_number", "part_name", "odometer_km", "cause_category", "failure_description", "status")},
        "claim": run.claim,
        "transcript": run.transcript,
    }
