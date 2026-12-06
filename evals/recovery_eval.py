"""Supplier recovery agent eval: 14 messy claims, exact-match scoring plus the grounding check.

    python -m evals.recovery_eval                       # Gemini planner, all cases
    python -m evals.recovery_eval --planner rules       # deterministic planner (free)
    python -m evals.recovery_eval E02 E13 --label smoke  # selected cases

A case passes only if the agent finished, every expected field (decision, reason code, part, supplier, amount)
matches exactly, and the grounding check found no value a tool did not return.
Writes evals/results/<run_id>/: results.jsonl and summary.json (shown on the Impact & Proof screen).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
from datetime import datetime
from pathlib import Path

from app.core.config import get_settings
from app.db.session import init_engine
from app.recovery.agent import RecoveryAgent

ROOT = Path(__file__).resolve().parent
CASES = ROOT / "datasets" / "recovery_cases.json"
FIELDS = ("decision", "reason_code", "part_number", "supplier", "amount")


def load_cases(ids: list[str] | None = None) -> list[dict]:
    cases = json.loads(CASES.read_text(encoding="utf-8"))
    return [c for c in cases if not ids or c["id"] in ids]


def score(case: dict, out: dict) -> dict:
    mismatches = {}
    for field, want in case["expect"].items():
        got = out.get(field)
        same = (got is not None and want is not None and abs(float(got) - float(want)) < 0.005) if field == "amount" and got is not None and want is not None else got == want
        if not same:
            mismatches[field] = {"expected": want, "got": got}
    passed = out.get("status") == "DONE" and not mismatches and not out.get("grounding_errors")
    return {"case": case["id"], "claim_id": case["claim_id"], "tests": case["tests"], "passed": passed,
            "mismatches": mismatches, "grounding_errors": out.get("grounding_errors", []), "error": out.get("error"),
            "decision": out.get("decision"), "reason_code": out.get("reason_code"), "amount": out.get("amount"),
            "steps": len(out.get("steps", [])), "model_calls": out.get("model_calls"), "tokens": out.get("tokens"),
            "latency_ms": out.get("latency_ms"), "cost_inr": out.get("cost_inr")}


def summarise(rows: list[dict], meta: dict) -> dict:
    def pct(values, p):
        values = sorted(v for v in values if v is not None)
        return values[min(len(values) - 1, round(p / 100 * (len(values) - 1)))] if values else None

    lat = [r["latency_ms"] for r in rows]
    cost = [r["cost_inr"] for r in rows if r["cost_inr"] is not None]
    block = {
        "cases": len(rows),
        "passed": sum(r["passed"] for r in rows),
        "claim_success_rate": sum(r["passed"] for r in rows) / len(rows) if rows else 0,
        "decision_accuracy": sum(not ({"decision", "reason_code"} & set(r["mismatches"])) for r in rows) / len(rows) if rows else 0,
        "grounding_violations": sum(bool(r["grounding_errors"]) for r in rows),
        "wrong_recoveries": sum(r["decision"] == "RECOVER" and not r["passed"] for r in rows),
        "latency_ms": {"p50": pct(lat, 50), "p90": pct(lat, 90), "max": max(lat) if lat else None},
        "cost_per_claim_inr": {"mean": round(statistics.mean(cost), 3) if cost else None},
        "avg_model_calls": round(statistics.mean(r["model_calls"] or 0 for r in rows), 1) if rows else None,
        "failures": [{"case": r["case"], "mismatches": r["mismatches"], "grounding": r["grounding_errors"], "error": r["error"]}
                     for r in rows if not r["passed"]],
    }
    return {"meta": meta, "overall": block, "blocks": {"recovery": {"all": block, "cases": rows}}}


async def run(ids: list[str] | None, planner: str, label: str, concurrency: int) -> Path:
    settings = get_settings()
    init_engine(settings.database_url)
    cases = load_cases(ids)
    sem = asyncio.Semaphore(concurrency)
    agent = RecoveryAgent(settings, planner_kind=planner)

    async def one(case):
        async with sem:
            out = await agent.run(case["claim_id"])
            row = score(case, out)
            mark = "PASS" if row["passed"] else "FAIL"
            print(f"{mark} {case['id']} {case['claim_id']:7} {out.get('decision')}/{out.get('reason_code')} "
                  f"{out.get('amount')}  {row['latency_ms']} ms  {row['mismatches'] or ''}{row['grounding_errors'] or ''}")
            return row

    rows = await asyncio.gather(*(one(c) for c in cases))
    run_id = datetime.now().strftime("%Y%m%d-%H%M%S") + f"-{label}"
    from evals.report import _long

    out_dir = _long(ROOT / "results" / run_id)  # Windows long-path safe
    out_dir.mkdir(parents=True, exist_ok=True)
    planner_name = settings.gemini_text_model if planner == "gemini" else "rules"
    meta = {"run_id": run_id, "label": label, "modes": ["recovery"], "planner": planner_name,
            "live_model": planner_name, "dataset": CASES.name, "cases": len(rows),
            "speech_source": "dealer-portal claims (text)", "noise_source": "none",
            "cost_basis": "Gemini usage metadata x configured USD rates"}
    summary = summarise(list(rows), meta)
    (out_dir / "results.jsonl").write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
    o = summary["overall"]
    print(f"\n{o['passed']}/{o['cases']} passed · grounding violations {o['grounding_violations']} · "
          f"wrong recoveries {o['wrong_recoveries']} · p50 {o['latency_ms']['p50']} ms · "
          f"INR {o['cost_per_claim_inr']['mean']} per claim\n-> {out_dir}")
    return out_dir


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("ids", nargs="*")
    ap.add_argument("--planner", choices=["gemini", "rules"], default="gemini")
    ap.add_argument("--label", default=None)
    ap.add_argument("--concurrency", type=int, default=3)
    a = ap.parse_args()
    asyncio.run(run(a.ids or None, a.planner, a.label or f"recovery-{a.planner}", a.concurrency))


if __name__ == "__main__":
    main()
