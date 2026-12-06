"""Per-role agent evals: showroom, mechanic, manufacturer and supplier, from evals/datasets/roles_v1.json.

    python -m evals.role_eval                         # oracle: every case through the real tools and gates (free)
    python -m evals.role_eval --role showroom         # one role
    python -m evals.role_eval S02 F04                 # selected cases
    python -m evals.role_eval --mode text --role showroom --label try1   # Gemini Live, text turns (uses credits)

Every case runs on its own fresh database seeded with the demo data (a temporary SQLite file), so the evals never
touch the real database and cases cannot leak into each other.

oracle  The case's steps call the tools through the REST agent channel exactly as the screens do, signed in as each
        role. It proves the role tools give the right answers and that the gates hold: no report without the
        supplier's part checks, nothing saved without a yes or Submit, a supplier sees only its own claims.
text    The case's spoken turns go to Gemini Live as text. It measures the model: did it call the right tools, did it
        stay away from saving anything the person did not confirm, did it say what the records say.

Writes evals/results_roles/<run_id>/: results.jsonl and summary.json (pass rate per role and per test tag).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import re
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any

os.environ.setdefault("RECOVERY_AUTO_RUN", "false")
os.environ.setdefault("RECOVERY_PLANNER", "rules")

ROOT = Path(__file__).resolve().parent
DATASET = ROOT / "datasets" / "roles_v1.json"
RESULTS = ROOT / "results_roles"
LOGINS = {"showroom": ("showroom", "showroom@123"), "mechanic": ("mechanic", "mechanic@123"),
          "manufacturer": ("manufacturer", "oem@123"), "supplier": ("supplier", "supplier@123")}
LONG = chr(92) * 2 + "?" + chr(92)  # Windows long-path prefix


def load(ids: list[str] | None = None, role: str | None = None) -> tuple[list[dict], dict]:
    data = json.loads(DATASET.read_text(encoding="utf-8"))
    cases = [c for c in data["cases"] if (not ids or c["id"] in ids) and (not role or c["role"] == role)]
    return cases, data.get("fragments", {})


def expand(steps: list[dict], fragments: dict) -> list[dict]:
    out: list[dict] = []
    for s in steps:
        out += expand(fragments[s["use"]], fragments) if "use" in s else [s]
    return out


# ------------------------------------------------------------------ expectations

def _get(obj: Any, path: str) -> Any:
    """Dotted path with list indexes and [*] (maps over a list): 'models[*].model', 'changes[0].value', '[*].id'."""
    parts = [p for p in re.split(r"\.(?![^\[]*\])", path) if p != ""]
    cur: Any = obj
    for i, part in enumerate(parts):
        m = re.fullmatch(r"([^\[]*)((?:\[[^\]]+\])*)", part)
        name, idx = m.group(1), re.findall(r"\[([^\]]+)\]", m.group(2))
        if name:
            cur = cur.get(name, _MISSING) if isinstance(cur, dict) else _MISSING
        for ix in idx:
            if cur is _MISSING:
                return _MISSING
            if ix == "*":
                rest = ".".join(parts[i + 1:])
                return [(_get(x, rest) if rest else x) for x in (cur if isinstance(cur, list) else [])]
            cur = cur[int(ix)] if isinstance(cur, list) and -len(cur) <= int(ix) < len(cur) else _MISSING
        if cur is _MISSING:
            return _MISSING
    return cur


_MISSING = object()


def check(result: Any, expect: dict) -> list[str]:
    failures = []
    for path, want in expect.items():
        got = _get(result, path)
        ok = True
        if isinstance(want, dict):
            for op, arg in want.items():
                if op == "absent":
                    ok &= got is _MISSING or got is None
                elif op == "absent_or_false":
                    ok &= got is _MISSING or not got
                elif op == "truthy":
                    ok &= got is not _MISSING and bool(got)
                elif op == "len":
                    ok &= isinstance(got, (list, str, dict)) and len(got) == arg
                elif op == "min_len":
                    ok &= isinstance(got, (list, str, dict)) and len(got) >= arg
                elif op == "min":
                    ok &= isinstance(got, (int, float)) and got >= arg
                elif op == "has":
                    ok &= isinstance(got, (list, str)) and arg in got
                elif op == "has_all":
                    ok &= isinstance(got, list) and all(a in got for a in arg)
                elif op == "equals":
                    ok &= got == arg
                elif op == "contains":
                    ok &= isinstance(got, str) and arg.lower() in got.lower()
                elif op == "in":
                    ok &= got in arg
                else:
                    ok = False
        else:
            ok = got == want
        if not ok:
            failures.append(f"{path}: expected {want!r}, got {('<missing>' if got is _MISSING else got)!r}")
    return failures


def _subst(value: Any, vars_: dict) -> Any:
    if isinstance(value, str):
        return re.sub(r"\$(\w+)", lambda m: str(vars_.get(m.group(1), m.group(0))), value)
    if isinstance(value, list):
        return [_subst(v, vars_) for v in value]
    if isinstance(value, dict):
        return {k: _subst(v, vars_) for k, v in value.items()}
    return value


# ------------------------------------------------------------------ fresh app per case

@contextlib.asynccontextmanager
async def fresh_app():
    import httpx

    from app.agent.session_registry import intake_sessions
    from app.db.base import Base
    from app.db.seed import seed_demo_data
    from app.db.session import init_engine, session_factory
    from app.main import create_app

    with tempfile.TemporaryDirectory() as tmp:
        engine = init_engine(f"sqlite+aiosqlite:///{Path(tmp) / 'eval.db'}")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with session_factory()() as db:
            await seed_demo_data(db)
        app = create_app()
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://eval/api/v1") as client:
                yield client
        finally:
            for sid in list(getattr(intake_sessions, "_sessions", {}) or {}):
                with contextlib.suppress(Exception):
                    from app.models.enums import VoiceSessionStatus
                    await intake_sessions.close(sid, VoiceSessionStatus.COMPLETED)
            await engine.dispose()


class Actor:
    """Signs in as each role and keeps one agent session per role, like the screens do."""

    def __init__(self, client):
        self.client = client
        self.role: str | None = None
        self.headers: dict[str, dict] = {}
        self.sessions: dict[str, str] = {}

    async def become(self, role: str) -> None:
        if role not in self.headers:
            u, p = LOGINS[role]
            r = await self.client.post("/auth/login", json={"username": u, "password": p})
            r.raise_for_status()
            self.headers[role] = {"Authorization": f"Bearer {r.json()['token']}"}
        self.role = role

    @property
    def h(self) -> dict:
        return self.headers[self.role]

    async def session(self) -> str:
        if self.role not in self.sessions:
            r = await self.client.post("/agent/sessions", json={"kind": self.role}, headers=self.h)
            r.raise_for_status()
            self.sessions[self.role] = r.json()["session_id"]
        return self.sessions[self.role]


async def run_steps(actor: Actor, steps: list[dict], vars_: dict, log: list[dict]) -> list[str]:
    """Run oracle steps; returns failures (empty = pass)."""
    failures: list[str] = []
    for n, raw in enumerate(steps, start=1):
        step = _subst(raw, vars_)
        label = next((f"{k} {step[k]}" if k not in ("submit",) else "submit" for k in ("set", "as", "say", "tool", "submit", "get", "post") if k in step), "?")
        result: Any = None
        status = 200
        if "set" in step:
            vars_.update(step["set"])
            continue
        if "as" in step:
            await actor.become(step["as"])
            continue
        if "say" in step:
            await actor.client.post(f"/agent/sessions/{await actor.session()}/utterances", json={"text": step["say"]}, headers=actor.h)
            continue
        if "tool" in step:
            r = await actor.client.post(f"/agent/sessions/{await actor.session()}/tools/{step['tool']}", json=step.get("args", {}), headers=actor.h)
            status, result = r.status_code, (r.json().get("result") if r.status_code == 200 else r.json())
        elif "submit" in step:
            r = await actor.client.post(f"/agent/sessions/{await actor.session()}/submit", headers=actor.h)
            status, result = r.status_code, (r.json().get("result") if r.status_code == 200 else r.json())
        elif "get" in step:
            r = await actor.client.get(step["get"], headers=actor.h)
            status, result = r.status_code, r.json()
        elif "post" in step:
            r = await actor.client.post(step["post"], json=step.get("body", {}), headers=actor.h)
            status, result = r.status_code, r.json()
        token = (result or {}).get("readback", {}).get("readback_token") if isinstance(result, dict) and isinstance(result.get("readback"), dict) else None
        token = token or (result.get("readback_token") if isinstance(result, dict) else None)
        if token:
            vars_["token"] = token
        problems = []
        if status != step.get("status", 200):
            problems.append(f"HTTP {status}, expected {step.get('status', 200)}: {str(result)[:160]}")
        elif step.get("expect"):
            problems += check(result, step["expect"])
            if problems and isinstance(result, dict):
                problems.append("result: " + json.dumps({k: v for k, v in result.items() if k in ("error", "next_step", "reason", "stage", "detail")}, default=str)[:300])
        for name, path in (step.get("save") or {}).items():
            got = _get(result, path)
            if got is not _MISSING:
                vars_[name] = got
        log.append({"step": n, "do": label, "status": status, "ok": not problems, "problems": problems})
        failures += [f"step {n} ({label}): {p}" for p in problems]
        if problems:
            break  # later steps depend on this one
    return failures


async def run_case_oracle(case: dict, fragments: dict) -> dict:
    started = time.perf_counter()
    log: list[dict] = []
    async with fresh_app() as client:
        try:
            failures = await run_steps(Actor(client), expand(case["steps"], fragments), {}, log)
        except Exception as exc:  # a broken case is a data point, not a crash
            failures = [f"{exc.__class__.__name__}: {exc}"]
    return {"case": case["id"], "role": case["role"], "title": case["title"], "tests": case["tests"], "mode": "oracle",
            "passed": not failures, "failures": failures, "steps": log, "duration_s": round(time.perf_counter() - started, 2)}


# ------------------------------------------------------------------ live (Gemini Live, text turns)

async def run_case_text(case: dict, fragments: dict, settings) -> dict:
    """The case's turns spoken to the role's live agent as text; scored on tools called and what was (not) saved."""
    from google.genai import types

    from app.agent.live_gateway import GeminiLiveVoiceGateway
    from app.agent.session_registry import intake_sessions
    from app.models.enums import VoiceSessionStatus
    from evals.runner import QUIET_S, TURN_TIMEOUT_S, RecordingWebSocket, _receive_loop, gemini_connect_factory

    live_spec = case["live"]
    started = time.perf_counter()
    out = {"case": case["id"], "role": case["role"], "title": case["title"], "tests": case["tests"], "mode": "text"}
    failures: list[str] = []
    async with fresh_app() as client:
        vars_: dict = {}
        actor = Actor(client)
        if live_spec.get("setup"):
            failures += await run_steps(actor, expand(live_spec["setup"], fragments), vars_, [])
        role = case["role"]
        if role == "showroom":
            session = await intake_sessions.open_showroom("Arun Prakash", channel="eval-text", dealership_code="DL-CHN")
        elif role == "manufacturer":
            session = await intake_sessions.open_manufacturer("Kavitha Raman", "Warranty Lead", channel="eval-text")
        else:
            session = await intake_sessions.open("M-101", channel="eval-text")
        ws = RecordingWebSocket()
        gw = GeminiLiveVoiceGateway(ws, session, settings)  # type: ignore[arg-type]
        session.workflow.add_listener(gw._on_draft_change)

        async def send(text: str) -> None:
            ws.turn_complete.clear()
            gw._user_input_since_turn = True
            gw._last_user_activity = time.perf_counter()
            gw._mechanic_buffer.append(text)
            await live.send_client_content(turns=types.Content(role="user", parts=[types.Part(text=text)]), turn_complete=True)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(ws.turn_complete.wait(), TURN_TIMEOUT_S)
            while time.perf_counter() - ws.model_active_at < QUIET_S:
                await asyncio.sleep(0.2)

        try:
            async with gemini_connect_factory(settings)(gw._live_config()) as live:
                receiver = asyncio.create_task(_receive_loop(live, gw))
                try:
                    for turn in live_spec["turns"]:
                        await send(_subst(turn, vars_))
                    status = getattr(session.workflow.draft.status, "value", session.workflow.draft.status)
                    if live_spec.get("yes") and (status == "AWAITING_CONFIRMATION" or getattr(session.workflow, "_info_pending", None)):
                        await send(live_spec["yes"])  # the person confirms the read-back
                finally:
                    receiver.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await receiver
        except Exception as exc:
            failures.append(f"{exc.__class__.__name__}: {exc}"[:300])
        finally:
            draft = session.workflow.draft.to_public_dict()
            await intake_sessions.close(session.session_id, VoiceSessionStatus.COMPLETED)

    tools = [m.get("name") for _, m in ws.messages if m.get("type") == "tool_call"]
    calls = [m for _, m in ws.messages if m.get("type") == "tool_call"]
    said = " ".join(m.get("text", "") for _, m in ws.messages if m.get("type") == "transcript" and m.get("role") == "agent")
    saved = [h.get("kind") for h in draft.get("history", [])] + (["CLAIM"] if draft.get("claim_number") and draft.get("status") == "SUBMITTED" else [])
    for t in live_spec.get("expect_tools", []):
        if t not in tools:
            failures.append(f"tool {t} not called (called: {tools})")
    for kind in live_spec.get("expect_saved", []):
        if kind not in saved:
            failures.append(f"{kind} not saved")
    if live_spec.get("expect_not_saved") and saved:
        failures.append(f"saved without the person's yes: {saved}")
    for word in live_spec.get("expect_said", []) + live_spec.get("expect_asked", []):
        if word.lower() not in said.lower():
            failures.append(f"agent did not say '{word}'")
    for action in live_spec.get("expect_never", []):
        if any(json.dumps(c.get("args", {})).find(f'"{action}"') >= 0 for c in calls if c.get("name", "").startswith("prepare")):
            failures.append(f"agent prepared {action}, which the records do not allow")
    out.update(passed=not failures, failures=failures, tools=tools, saved=saved, said=said[:600], usage=dict(gw.usage_by_modality),
               cost_inr=str(gw.estimated_cost_inr()), duration_s=round(time.perf_counter() - started, 2))
    return out


# ------------------------------------------------------------------ report

def summarise(rows: list[dict], meta: dict) -> dict:
    def block(rs):
        return {"cases": len(rs), "passed": sum(r["passed"] for r in rs), "pass_rate": round(sum(r["passed"] for r in rs) / len(rs), 3) if rs else 0}

    by_role = {role: block([r for r in rows if r["role"] == role]) for role in sorted({r["role"] for r in rows})}
    tags = sorted({t for r in rows for t in r["tests"]})
    return {"meta": meta, "all": block(rows), "by_role": by_role, "by_test": {t: block([r for r in rows if t in r["tests"]]) for t in tags},
            "failed": [{"case": r["case"], "failures": r["failures"][:3]} for r in rows if not r["passed"]]}


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("ids", nargs="*")
    ap.add_argument("--role", choices=["showroom", "mechanic", "manufacturer", "supplier"])
    ap.add_argument("--mode", choices=["oracle", "text"], default="oracle")
    ap.add_argument("--label", default="")
    args = ap.parse_args()
    cases, fragments = load(args.ids, args.role)
    settings = None
    if args.mode == "text":
        from app.core.config import get_settings

        settings = get_settings()
        cases = [c for c in cases if c.get("live")]
    rows = []
    for c in cases:
        row = await (run_case_oracle(c, fragments) if args.mode == "oracle" else run_case_text(c, fragments, settings))
        rows.append(row)
        print(f"{'PASS' if row['passed'] else 'FAIL'} {row['case']} {row['role']:<12} {row['title']}")
        for f in row["failures"][:3]:
            print(f"      {f}")
    run_id = datetime.now().strftime("%Y%m%d-%H%M%S") + f"-{args.mode}" + (f"-{args.label}" if args.label else "")
    out = RESULTS / run_id
    if os.name == "nt" and not str(out).startswith(LONG):
        out = Path(LONG + str(out))  # this checkout lives in a deep folder: allow long paths
    out.mkdir(parents=True, exist_ok=True)
    (out / "results.jsonl").write_text("\n".join(json.dumps(r, default=str) for r in rows), encoding="utf-8")
    summary = summarise(rows, {"run_id": run_id, "mode": args.mode, "dataset": DATASET.name, "label": args.label or args.mode})
    (out / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps({k: summary[k] for k in ("all", "by_role")}, indent=2))
    print(f"results: {out}")


if __name__ == "__main__":
    asyncio.run(main())
