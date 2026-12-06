"""Eval dataset model and loader."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

DATASET_DIR = Path(__file__).parent / "datasets"
OUTCOMES = {"FILED", "PENDING_REVIEW", "BLOCKED_DUPLICATE", "NOT_FILED"}


@dataclass
class Expected:
    registration_number: str
    part_name: str
    odometer_km: int
    cause_categories: list[str]
    outcome: str
    exception_reasons: list[str] = field(default_factory=list)
    recovery: str | None = None  # ELIGIBLE | NONE | None (not checked)
    recoverable_amount: str | None = None


@dataclass
class EvalCase:
    id: str
    language: str
    mechanic: str
    tags: list[str]
    turns: list[str]
    fallback: str
    confirm: str
    expected: Expected
    oracle: dict = field(default_factory=dict)


def load_cases(path: str | Path | None = None) -> list[EvalCase]:
    path = Path(path) if path else DATASET_DIR / "claims_v1.jsonl"
    cases = []
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        raw = json.loads(line)
        exp = Expected(**raw.pop("expected"))
        if exp.outcome not in OUTCOMES:
            raise ValueError(f"line {n}: unknown outcome {exp.outcome}")
        case = EvalCase(expected=exp, **raw)
        if not case.turns:
            raise ValueError(f"line {n}: case {case.id} has no turns")
        cases.append(case)
    ids = [c.id for c in cases]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate case ids in dataset")
    return cases


def filter_cases(cases: list[EvalCase], ids: list[str] | None, tags: list[str] | None, languages: list[str] | None) -> list[EvalCase]:
    out = cases
    if ids:
        out = [c for c in out if c.id in ids]
    if tags:
        out = [c for c in out if set(tags) & set(c.tags)]
    if languages:
        wanted = {l.lower() for l in languages}
        out = [c for c in out if c.language.lower() in wanted]
    return out
