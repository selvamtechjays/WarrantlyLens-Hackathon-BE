"""Aggregate scored results into summary.json + report.md, and compare two runs."""

from __future__ import annotations

import json
import sys
from collections import defaultdict
from pathlib import Path

from app.services.performance_metrics import distribution

FIELD_NAMES = ("registration_number", "part_name", "odometer_km", "cause_category")


def _pct(x: float | None) -> str:
    return "–" if x is None else f"{x * 100:.0f}%"


def _ms(x) -> str:
    return "–" if x is None else f"{x:,.0f}"


def block_key(r: dict) -> str:
    if r["mode"] != "audio":
        return r["mode"]
    if r["snr_db"] is None:
        return "audio · clean"
    return f"audio · {r['noise']} · {r['snr_db']:g} dB SNR"


def aggregate(rows: list[dict]) -> dict:
    if not rows:
        return {}
    n = len(rows)
    latencies = [v for r in rows for v in r["first_audio_latency_ms"]]
    costs = [float(r["estimated_cost_inr"]) for r in rows if r["mode"] != "oracle"]
    return {
        "cases": n,
        "claim_success_rate": sum(r["success"] for r in rows) / n,
        "field_accuracy": {f: sum(r["fields"][f] for r in rows) / n for f in FIELD_NAMES},
        "mean_field_accuracy": sum(r["field_accuracy"] for r in rows) / n,
        "outcome_accuracy": sum(r["outcome_ok"] for r in rows) / n,
        "wrong_claims_filed": sum(r["wrong_claim_filed"] for r in rows),
        "premature_submit_attempts_blocked": sum(r["premature_submit_attempts"] for r in rows),
        "errors": sum(1 for r in rows if r["error"]),
        "needed_fallback_rate": sum(r["needed_fallback"] for r in rows) / n,
        "vad_fallback_turns": sum(r["vad_fallbacks"] for r in rows),
        "avg_turns": sum(r["turns"] for r in rows) / n,
        "first_audio_latency_ms": distribution(latencies),
        "seconds_per_case": distribution([r["duration_s"] for r in rows]),
        "cost_per_case_inr": distribution(costs),
    }


def summarize(rows: list[dict], meta: dict) -> dict:
    by_block: dict[str, list] = defaultdict(list)
    for r in rows:
        by_block[block_key(r)].append(r)
    summary = {"meta": meta, "overall": aggregate(rows), "blocks": {}}
    for key, block_rows in by_block.items():
        by_lang, by_tag = defaultdict(list), defaultdict(list)
        for r in block_rows:
            by_lang[r["language"]].append(r)
            for t in r["tags"] or ["untagged"]:
                by_tag[t].append(r)
        summary["blocks"][key] = {
            "all": aggregate(block_rows),
            "by_language": {k: aggregate(v) for k, v in sorted(by_lang.items())},
            "by_tag": {k: aggregate(v) for k, v in sorted(by_tag.items())},
        }
    return summary


def render_markdown(summary: dict, rows: list[dict]) -> str:
    meta = summary["meta"]
    out = [
        "# WarrantyLens Voice Agent Eval Report",
        "",
        f"- Run: `{meta.get('run_id')}`  label: **{meta.get('label') or '-'}**",
        f"- Model: `{meta.get('live_model')}`  dataset: `{meta.get('dataset')}` ({meta.get('cases')} cases)",
        f"- Speech source: {meta.get('speech_source')}  ·  noise source: {meta.get('noise_source')}",
        f"- Cost basis: {meta.get('cost_basis')}",
        "",
        "## Headline by condition",
        "",
        "| Condition | Cases | Claim success | Field acc. | Outcome acc. | Wrong claims filed | Fallback needed | VAD fallbacks | First-audio p50 / p95 ms | Cost / case ₹ (mean) |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for key, block in summary["blocks"].items():
        a = block["all"]
        lat = a["first_audio_latency_ms"]
        out.append(
            f"| {key} | {a['cases']} | {_pct(a['claim_success_rate'])} | {_pct(a['mean_field_accuracy'])} | {_pct(a['outcome_accuracy'])} "
            f"| {a['wrong_claims_filed']} | {_pct(a['needed_fallback_rate'])} | {a['vad_fallback_turns']} | {_ms(lat['p50'])} / {_ms(lat['p95'])} "
            f"| {a['cost_per_case_inr']['mean'] if a['cost_per_case_inr']['mean'] is not None else '–'} |"
        )
    out += ["", "## Field accuracy by condition", "", "| Condition | Vehicle | Part | Odometer | Cause category |", "|---|---|---|---|---|"]
    for key, block in summary["blocks"].items():
        f = block["all"]["field_accuracy"]
        out.append(f"| {key} | {_pct(f['registration_number'])} | {_pct(f['part_name'])} | {_pct(f['odometer_km'])} | {_pct(f['cause_category'])} |")

    for key, block in summary["blocks"].items():
        out += ["", f"## {key}: by language", "", "| Language | Cases | Claim success | Field acc. | Outcome acc. | First-audio p50 ms |", "|---|---|---|---|---|---|"]
        for lang, a in block["by_language"].items():
            out.append(f"| {lang} | {a['cases']} | {_pct(a['claim_success_rate'])} | {_pct(a['mean_field_accuracy'])} | {_pct(a['outcome_accuracy'])} | {_ms(a['first_audio_latency_ms']['p50'])} |")
        out += ["", f"### {key}: by scenario tag", "", "| Tag | Cases | Claim success | Outcome acc. |", "|---|---|---|---|"]
        for tag, a in block["by_tag"].items():
            out.append(f"| {tag} | {a['cases']} | {_pct(a['claim_success_rate'])} | {_pct(a['outcome_accuracy'])} |")

    failures = [r for r in rows if not r["success"]]
    out += ["", f"## Failures ({len(failures)})", ""]
    for r in failures:
        wrong = [f for f, ok in r["fields"].items() if not ok]
        out.append(f"### {r['case_id']} · {block_key(r)}")
        out.append(f"- Expected **{r['expected_outcome']}**, got **{r['actual_outcome']}**; wrong fields: {', '.join(wrong) or 'none'}"
                   + (f"; exceptions mismatch" if not r["exceptions_ok"] else "") + (f"; recovery mismatch" if not r["recovery_ok"] else ""))
        out.append(f"- Captured: `{json.dumps(r['draft'], ensure_ascii=False)}`")
        if r["error"]:
            out.append(f"- Error: `{r['error']}`")
        out.append(f"- Tools: {' → '.join(r['tool_calls']) or 'none'}")
        for line in r["transcript"][:12]:
            out.append(f"  - **{line['role']}**: {line['text']}")
        out.append("")
    return "\n".join(out)


def compare(run_a: Path, run_b: Path) -> str:
    a = json.loads((run_a / "summary.json").read_text(encoding="utf-8"))
    b = json.loads((run_b / "summary.json").read_text(encoding="utf-8"))
    lines = [f"Comparing {a['meta']['run_id']} ({a['meta'].get('label')}) -> {b['meta']['run_id']} ({b['meta'].get('label')})", ""]
    for key in sorted(set(a["blocks"]) | set(b["blocks"])):
        if key not in a["blocks"] or key not in b["blocks"]:
            continue
        x, y = a["blocks"][key]["all"], b["blocks"][key]["all"]
        lines.append(
            f"{key}: success {_pct(x['claim_success_rate'])} -> {_pct(y['claim_success_rate'])}, "
            f"field {_pct(x['mean_field_accuracy'])} -> {_pct(y['mean_field_accuracy'])}, "
            f"wrong claims {x['wrong_claims_filed']} -> {y['wrong_claims_filed']}, "
            f"p50 {_ms(x['first_audio_latency_ms']['p50'])} -> {_ms(y['first_audio_latency_ms']['p50'])} ms"
        )
    return "\n".join(lines)


def _long(path: Path) -> Path:
    import os

    path = path.resolve()
    if os.name == "nt" and not str(path).startswith(chr(92) * 2 + "?"):
        path = Path(chr(92) * 2 + "?" + chr(92) + str(path))
    return path


def rebuild(run_dir: Path, label: str = "") -> dict:
    """Regenerate summary.json + report.md from results.jsonl (e.g. after a run was stopped early)."""
    run_dir = _long(run_dir)
    rows = [json.loads(line) for line in (run_dir / "results.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    name = run_dir.name
    meta = {"run_id": name, "label": label or name.split("-", 2)[-1], "live_model": "gemini-3.8-live", "dataset": "claims_v1.jsonl",
            "cases": len({r["case_id"] for r in rows}), "modes": sorted({r["mode"] for r in rows}),
            "speech_source": "Gemini TTS (synthetic voices)" if any(r["mode"] == "audio" for r in rows) else "text",
            "noise_source": ", ".join(sorted({r["noise_source"] for r in rows if r.get("noise_source")})) or "none",
            "partial": True, "cost_basis": "Live API usage metadata x per-modality USD rates"}
    summary = summarize(rows, meta)
    (run_dir / "summary.json").write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
    (run_dir / "report.md").write_text(render_markdown(summary, rows), encoding="utf-8")
    return summary


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "compare":
        print(compare(_long(Path(sys.argv[2])), _long(Path(sys.argv[3]))))
    elif len(sys.argv) >= 3 and sys.argv[1] == "rebuild":
        s = rebuild(Path(sys.argv[2]))
        for key, block in s["blocks"].items():
            a = block["all"]
            print(f"{key:<36} cases={a['cases']:<3} success={a['claim_success_rate']:.0%} fields={a['mean_field_accuracy']:.0%} wrong={a['wrong_claims_filed']} p50={a['first_audio_latency_ms']['p50']}")
    else:
        print("usage: python -m evals.report compare <run_a> <run_b> | rebuild <run_dir>")
