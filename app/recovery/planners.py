"""Planners decide the recovery agent's next step.

GeminiPlanner: Gemini chooses each tool call (function calling, mode ANY) and reads the messy note.
RulePlanner: a deterministic planner with the same tools. It costs nothing and is used by tests, by the
free Demo Replay, and as an offline fallback. It reads notes with simple keyword rules, so it is weaker on
free text than Gemini (that is what the evals measure).
"""

from __future__ import annotations

import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from app.core.config import Settings, make_genai_client
from app.recovery.prompts import SYSTEM_PROMPT
from app.recovery.tools import TOOL_DECLARATIONS


@dataclass
class Call:
    name: str
    args: dict
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])


@dataclass
class Turn:
    calls: list[Call]
    latency_ms: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    text: str | None = None


class GeminiPlanner:
    def __init__(self, settings: Settings) -> None:
        from google.genai import types

        self.types = types
        self.client = make_genai_client(settings)
        self.model = settings.gemini_text_model
        self.name = settings.gemini_text_model
        self.contents: list[Any] = []
        self.config = types.GenerateContentConfig(
            system_instruction=SYSTEM_PROMPT,
            tools=[types.Tool(function_declarations=[types.FunctionDeclaration(**d) for d in TOOL_DECLARATIONS])],
            tool_config=types.ToolConfig(function_calling_config=types.FunctionCallingConfig(mode="ANY")),
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            thinking_config=(types.ThinkingConfig(thinking_level=settings.recovery_thinking_level)
                             if settings.recovery_thinking_level else None),
        )

    def start(self, claim_ref: str) -> None:
        t = self.types
        self.contents = [t.Content(role="user", parts=[t.Part.from_text(text=f"Decide claim {claim_ref}.")])]

    async def next_turn(self) -> Turn:
        start = time.perf_counter()
        resp = await self.client.aio.models.generate_content(model=self.model, contents=self.contents, config=self.config)
        latency = round((time.perf_counter() - start) * 1000)
        usage = resp.usage_metadata
        in_tok = (usage.prompt_token_count or 0) if usage else 0
        out_tok = ((usage.candidates_token_count or 0) + (getattr(usage, "thoughts_token_count", 0) or 0)) if usage else 0
        content = resp.candidates[0].content if resp.candidates else None
        if content is not None:
            self.contents.append(content)  # keeps thought signatures for the next call
        calls = [Call(fc.name, dict(fc.args or {}), fc.id or uuid.uuid4().hex[:12]) for fc in (resp.function_calls or [])]
        text = resp.text if not calls else None
        return Turn(calls, latency, in_tok, out_tok, text)

    def observe(self, results: list[tuple[Call, dict]]) -> None:
        t = self.types
        parts = [t.Part.from_function_response(name=c.name, response={"result": r}) for c, r in results]
        self.contents.append(t.Content(role="user", parts=parts))

    def nudge(self, message: str) -> None:
        t = self.types
        self.contents.append(t.Content(role="user", parts=[t.Part.from_text(text=message)]))


FAULT_WORDS = re.compile(
    r"\b(accident|crash|collision|hit by|fell|dropped|misuse|abuse|neglect|left the ignition on|overload|flood)\w*",
    re.I,
)
ACTION_WORDS = re.compile(r"\b(replac|chang|swapp|fitted new|new)\w*", re.I)


def _identify_part(note: str, build: list[dict]) -> str | None:
    """Pick the one build-record part the note says was replaced; None when not exactly one."""
    text = note.lower()
    clauses = re.split(r"[,.;]| and ", text)

    def mentioned(component: str, where: str) -> bool:
        words = [w for w in re.findall(r"[a-z]+", component.lower()) if len(w) > 3]
        stems = [w[:-1] if w.endswith("s") else w for w in words]
        return any(s in where for s in stems) if stems else False

    candidates = [p for p in build if mentioned(p["component"], text)]
    if len(candidates) == 1:
        return candidates[0]["part_number"]
    acted = [p for p in candidates if any(mentioned(p["component"], c) and ACTION_WORDS.search(c) for c in clauses)]
    return acted[0]["part_number"] if len(acted) == 1 else None


class RulePlanner:
    name = "rules"

    def __init__(self) -> None:
        self.ref = ""
        self.seen: dict[str, dict] = {}
        self.part: str | None = None

    def start(self, claim_ref: str) -> None:
        self.ref, self.seen, self.part = claim_ref, {}, None

    def _submit(self, decision: str, reason: str, *, part=None, supplier=None, amount=None, why: str) -> Turn:
        return Turn([Call("submit_decision", {
            "claim_id": self.ref, "decision": decision, "reason_code": reason, "part_number": part,
            "supplier": supplier, "amount": amount, "explanation": why,
        })])

    async def next_turn(self) -> Turn:
        s = self.seen
        if "get_claim" not in s:
            return Turn([Call("get_claim", {"claim_id": self.ref}), Call("get_vehicle_history", {"claim_id": self.ref})])
        claim = s["get_claim"]
        if not claim.get("found"):
            return self._submit("NEEDS_INFO", "CLAIM_NOT_FOUND", why=f"Claim {self.ref} does not exist.")
        note = claim.get("mechanic_note") or ""
        if claim.get("cause_category") in ("ACCIDENT_DAMAGE", "MISUSE") or FAULT_WORDS.search(note):
            return self._submit("NO_RECOVERY", "NOT_SUPPLIER_FAULT", part=claim.get("part_number"),
                                why="The note describes accident, misuse or neglect, not a part defect.")
        if self.part is None:
            self.part = claim.get("part_number") or _identify_part(note, s["get_vehicle_history"].get("build_record", []))
            if self.part is None:
                return self._submit("NEEDS_INFO", "PART_NOT_IDENTIFIED",
                                    why="The note does not name exactly one replaced part from the build record.")
        args = {"claim_id": self.ref, "part_number": self.part}
        if "check_recovery_history" not in s:
            return Turn([Call("check_recovery_history", args), Call("find_supplier", args),
                         Call("check_supplier_contract", args)])
        if s["check_recovery_history"].get("already_recovered"):
            m = s["check_recovery_history"]["matches"][0]
            return self._submit("NO_RECOVERY", "DUPLICATE_CLAIM", part=self.part,
                                why=f"This repair was already recovered as {m['claim_id']}.")
        sup = s["find_supplier"]
        if sup["status"] in ("UNKNOWN_PART", "NOT_FITTED_TO_VEHICLE"):
            return self._submit("NEEDS_INFO", "PART_NOT_IDENTIFIED",
                                why=f"Part {self.part} is not in the catalogue or not fitted to this vehicle.")
        if sup["status"] == "IN_HOUSE_PART":
            return self._submit("NO_RECOVERY", "IN_HOUSE_PART", part=self.part,
                                why=f"{sup['component'].capitalize()} {self.part} is made in-house.")
        c = s["check_supplier_contract"]
        status = c["status"]
        if status == "COVERED":
            return self._submit("RECOVER", "COVERED_IN_WINDOW", part=self.part, supplier=c["supplier"],
                                amount=c["amount_owed"],
                                why=f"Failed at {c['months_in_service']} months, inside the {c['coverage_months']}-month "
                                    f"contract (window ends {c['window_end']}).")
        mapping = {
            "OUTSIDE_WINDOW": ("NO_RECOVERY", "OUTSIDE_WARRANTY_WINDOW"),
            "EXCLUDED_CAUSE": ("NO_RECOVERY", "NOT_SUPPLIER_FAULT"),
            "NO_CONTRACT": ("NEEDS_INFO", "NO_CONTRACT"),
            "IN_HOUSE_PART": ("NO_RECOVERY", "IN_HOUSE_PART"),
        }
        decision, reason = mapping.get(status, ("NEEDS_INFO", "PART_NOT_IDENTIFIED"))
        return self._submit(decision, reason, part=self.part if reason != "PART_NOT_IDENTIFIED" else None,
                            supplier=c.get("supplier") if decision != "NEEDS_INFO" or reason == "NO_CONTRACT" else None,
                            why=f"Contract check returned {status}.")

    def observe(self, results: list[tuple[Call, dict]]) -> None:
        for call, result in results:
            self.seen[call.name] = result

    def nudge(self, message: str) -> None:  # deterministic: nothing to correct
        pass
