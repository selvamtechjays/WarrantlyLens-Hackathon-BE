"""Run the WarrantyLens voice-agent evals.

Examples
  python -m evals.run --mode oracle                                  # dataset + harness check, no API calls
  python -m evals.run --mode text --label baseline                   # Gemini Live, typed turns
  python -m evals.run --mode audio --snr clean,20,10,5,0             # full voice path, noise sweep
  python -m evals.run --mode audio --snr 10 --noise impact_wrench --cases s1_tanglish_correction_demo
  python -m evals.run --mode audio --snr 5 --noise real              # your recorded workshop noise
  python -m evals.report compare evals/results/<runA> evals/results/<runB>

Each run writes evals/results/<run_id>/: results.jsonl, summary.json, report.md, performance.json.
Every block (mode x SNR) runs against a freshly seeded, isolated SQLite database.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import tempfile
import time
from datetime import datetime
from pathlib import Path

from app.core.config import get_settings, gemini_configured
from app.db.base import Base
from app.db.seed import seed_demo_data
from app.db.session import init_engine, session_factory
from app.services.performance_metrics import performance_report
from evals.dataset import DATASET_DIR, filter_cases, load_cases
from evals.report import render_markdown, summarize
from evals.runner import gemini_connect_factory, run_case_live, run_case_oracle
from evals.scoring import score_case

RESULTS_DIR = Path(__file__).parent / "results"


def parse_snr(value: str) -> list[float | None]:
    out: list[float | None] = []
    for token in value.split(","):
        token = token.strip().lower()
        out.append(None if token in ("clean", "none", "") else float(token))
    return out


async def reset_database(url: str) -> None:
    engine = init_engine(url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    async with session_factory()() as db:
        await seed_demo_data(db)


async def run_eval(args: argparse.Namespace, connect=None) -> Path:
    settings = get_settings()
    cases = filter_cases(load_cases(args.dataset), args.cases, args.tags, args.languages)
    if not cases:
        raise SystemExit("No cases selected")
    live_modes = [m for m in args.mode if m != "oracle"]
    if live_modes and not gemini_configured(settings) and connect is None:
        raise SystemExit("Gemini is not configured (GEMINI_API_KEY, or GEMINI_BACKEND=vertex + GOOGLE_CLOUD_PROJECT). Use --mode oracle to validate offline.")

    run_id = datetime.now().strftime("%Y%m%d-%H%M%S") + (f"-{args.label}" if args.label else "")
    out_dir = (Path(args.out) if args.out else RESULTS_DIR / run_id).resolve()
    if os.name == "nt" and not str(out_dir).startswith("\\\\?\\"):
        out_dir = Path("\\\\?\\" + str(out_dir))  # allow paths beyond Windows' 260-char limit
    out_dir.mkdir(parents=True, exist_ok=True)
    # Isolated DB in the system temp dir (short path: SQLite fails on very long Windows paths).
    db_dir = Path(tempfile.gettempdir()) / "warrantylens-evals"
    db_dir.mkdir(exist_ok=True)
    db_url = f"sqlite+aiosqlite:///{(db_dir / f'{run_id}.db').as_posix()}"
    connect = connect or (gemini_connect_factory(settings) if live_modes else None)

    blocks: list[tuple[str, float | None]] = []
    for mode in args.mode:
        if mode == "audio":
            blocks += [("audio", snr) for snr in parse_snr(args.snr)]
        else:
            blocks.append((mode, None))

    if "audio" in args.mode and connect is not None and live_modes and gemini_configured(settings):
        from evals.audio import prefetch_speech
        print(f"Preparing speech for {len(cases)} cases (cached after the first run)...")
        print(f"  {await prefetch_speech(cases, settings)} utterances ready")

    rows: list[dict] = []
    results_file = (out_dir / "results.jsonl").open("w", encoding="utf-8")
    for repeat in range(args.repeat):
        for mode, snr in blocks:
            await reset_database(db_url)
            label = f"{mode}" + (f" snr={snr}" if mode == "audio" else "") + (f" repeat={repeat + 1}" if args.repeat > 1 else "")
            print(f"\n== {label}: {len(cases)} cases")
            semaphore = asyncio.Semaphore(1 if mode == "oracle" else args.concurrency)

            async def one(case, mode=mode, snr=snr):
                async with semaphore:
                    t0 = time.perf_counter()
                    if mode == "oracle":
                        run = await run_case_oracle(case)
                    else:
                        run = await run_case_live(
                            case, mode=mode, settings=settings, connect=connect, snr_db=snr,
                            noise_profile=args.noise, pace=args.pace, seed=args.seed + repeat,
                        )
                    row = score_case(case, run)
                    row["repeat"] = repeat + 1
                    mark = "PASS" if row["success"] else "FAIL"
                    print(f"  {mark} {case.id:<40} {row['actual_outcome']:<18} fields {row['field_accuracy']:.0%}  {time.perf_counter() - t0:5.1f}s")
                    results_file.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
                    results_file.flush()
                    return row

            rows += await asyncio.gather(*(one(c) for c in cases))
            async with session_factory()() as db:
                perf = await performance_report(db)
            (out_dir / f"performance-{mode}-{'clean' if snr is None else snr}.json").write_text(json.dumps(perf, indent=2, default=str), encoding="utf-8")
    results_file.close()

    noise_sources = sorted({r["noise_source"] for r in rows if r.get("noise_source")})
    meta = {
        "run_id": run_id,
        "label": args.label,
        "live_model": settings.gemini_live_model,
        "dataset": Path(args.dataset).name if args.dataset else "claims_v1.jsonl",
        "cases": len(cases),
        "modes": args.mode,
        "snr": args.snr if "audio" in args.mode else None,
        "repeat": args.repeat,
        "speech_source": "recorded where present in evals/audio/recorded, else Gemini TTS" if "audio" in args.mode else "text",
        "noise_source": ", ".join(noise_sources) or "none",
        "cost_basis": "Live API usage metadata x configured per-modality USD rates (placeholders until set from current pricing)",
    }
    summary = summarize(rows, meta)
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
    (out_dir / "report.md").write_text(render_markdown(summary, rows), encoding="utf-8")
    o = summary["overall"]
    print(f"\nOverall: claim success {o['claim_success_rate']:.0%}, field accuracy {o['mean_field_accuracy']:.0%}, wrong claims filed {o['wrong_claims_filed']}")
    print(f"Report: {out_dir / 'report.md'}")
    return out_dir


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="WarrantyLens voice agent evals")
    p.add_argument("--mode", action="append", choices=["oracle", "text", "audio"], help="repeatable; default oracle")
    p.add_argument("--snr", default="clean,20,10,5", help="audio SNR levels in dB, comma separated; 'clean' = no noise")
    p.add_argument("--noise", default="workshop_mix", help="compressor | impact_wrench | engine_idle | workshop_mix | real")
    p.add_argument("--cases", type=lambda s: s.split(","), help="comma-separated case ids")
    p.add_argument("--tags", type=lambda s: s.split(","))
    p.add_argument("--languages", type=lambda s: s.split(","))
    p.add_argument("--dataset", default=str(DATASET_DIR / "claims_v1.jsonl"))
    p.add_argument("--concurrency", type=int, default=3)
    p.add_argument("--repeat", type=int, default=1, help="repeat each block to measure run-to-run variance")
    p.add_argument("--pace", type=float, default=1.0, help="audio streaming speed vs real time")
    p.add_argument("--seed", type=int, default=7)
    p.add_argument("--label", default="")
    p.add_argument("--out")
    return p


def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    args = build_parser().parse_args()
    args.mode = args.mode or ["oracle"]
    asyncio.run(run_eval(args))


if __name__ == "__main__":
    main()
