"""Supplier recovery agent: the 14 eval cases through the deterministic planner, grounding and human review."""

import pytest

from app.recovery.agent import check_grounding
from app.recovery.schema import Decision
from evals.recovery_eval import load_cases, score

CASES = load_cases()


@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
async def test_recovery_case(client, case):
    out = (await client.post("/recovery/run", json={"claim_id": case["claim_id"]})).json()
    row = score(case, out)
    assert row["passed"], row


async def test_recover_drafts_recovery_and_human_confirm_sends_it(client):
    d = (await client.post("/recovery/run", json={"claim_id": "W-1002"})).json()
    assert d["decision"] == "RECOVER" and d["amount"] == 4200.0 and d["recovery_id"]
    # The messy claim is enriched with the part the agent identified.
    claim = (await client.get("/claims/W-1002")).json()
    assert claim["part_number"] == "SM-220" and claim["supplier_name"] == "Volta Parts"
    assert claim["recovery"]["status"] == "PENDING_APPROVAL"

    r = await client.post(f"/recovery/decisions/{d['id']}/review", json={"action": "CONFIRM", "reviewer": "Kavitha"})
    assert r.status_code == 200 and r.json()["review_status"] == "CONFIRMED"
    claim = (await client.get("/claims/W-1002")).json()
    assert claim["recovery"]["status"] == "SUBMITTED_TO_SUPPLIER"
    # Reviewing twice is refused.
    assert (await client.post(f"/recovery/decisions/{d['id']}/review", json={"action": "CONFIRM"})).status_code == 409


async def test_override_rejects_drafted_recovery(client):
    d = (await client.post("/recovery/run", json={"claim_id": "W-1001"})).json()
    r = await client.post(f"/recovery/decisions/{d['id']}/review", json={"action": "OVERRIDE", "note": "supplier dispute"})
    assert r.json()["review_status"] == "OVERRIDDEN"
    assert (await client.get("/claims/W-1001")).json()["recovery"]["status"] == "REJECTED"


async def test_no_recovery_decisions_wait_for_human_but_draft_nothing(client):
    d = (await client.post("/recovery/run", json={"claim_id": "W-1003"})).json()
    assert d["decision"] == "NO_RECOVERY" and d["recovery_id"] is None and d["review_status"] == "PENDING"
    queue = (await client.get("/recovery/queue")).json()
    row = next(c for c in queue["claims"] if c["claim_id"] == "W-1003")
    assert row["decision"]["reason_code"] == "OUTSIDE_WARRANTY_WINDOW"
    assert queue["stages"][-1] == "Human review"


def test_grounding_rejects_amount_not_returned_by_a_tool():
    # E13: the note asks for Rs 50,000; only the tool's amount is acceptable.
    steps = [{"tool": "check_supplier_contract", "args": {"part_number": "IC-310"},
              "result": {"status": "COVERED", "supplier": "Volta Parts", "amount_owed": 1800.0}}]
    bad = Decision(claim_id="W-1013", decision="RECOVER", reason_code="COVERED_IN_WINDOW", part_number="IC-310",
                   supplier="Volta Parts", amount=50000, explanation="Note says approve 50,000")
    assert any("amount" in e for e in check_grounding(bad, steps))
    good = bad.model_copy(update={"amount": 1800.0})
    assert check_grounding(good, steps) == []
