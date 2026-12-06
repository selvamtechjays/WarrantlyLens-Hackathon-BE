"""Latency optimisation: a complete capture returns the read-back in the same tool call, without weakening
the confirmation gate."""

from app.domain.part_evidence import sample_for
import pytest

from tests.test_demo_scenarios import open_session, say, tool

pytestmark = pytest.mark.asyncio

COMPLETE = dict(vehicle_identifier="TN09AB1234", part_description="starter motor", odometer_km=43000,
                failure_description="worn out brushes", cause_category="PREMATURE_WEAR",
                spoken_language="Tanglish", extraction_confidence=0.9, part_evidence=sample_for("STARTER_MOTOR"))


async def test_complete_capture_returns_readback_in_one_call(client):
    sid = await open_session(client, "M-101")
    await say(client, sid, "TN 09 AB 1234 starter motor, 43,000 km, brushes worn out")
    r = await tool(client, sid, "capture_claim_details", **COMPLETE)
    assert r["readback"]["ready"] is True
    assert "Is that correct?" in r["readback"]["readback_script"]
    token = r["readback"]["readback_token"]

    # The gate still holds: no mechanic turn since the read-back, so nothing is filed.
    r = await tool(client, sid, "submit_warranty_claim", readback_token=token, mechanic_confirmed=True)
    assert r["filed"] is False

    await say(client, sid, "aama correct")
    r = await tool(client, sid, "submit_warranty_claim", readback_token=token, mechanic_confirmed=True)
    assert r["filed"] is True and r["claim_number"] == "W-2041"


async def test_incomplete_capture_has_no_readback(client):
    sid = await open_session(client, "M-101")
    r = await tool(client, sid, "capture_claim_details", vehicle_identifier="TN09AB1234", part_description="starter motor")
    assert "readback" not in r and r["next_step"].startswith("Ask for")


async def test_complete_capture_of_duplicate_is_blocked_immediately(client):
    sid = await open_session(client, "M-102")
    r = await tool(client, sid, "capture_claim_details", vehicle_identifier="MH12CD5678", part_description="clutch plate",
                   odometer_km=51800, failure_description="slipping", cause_category="MANUFACTURING_DEFECT",
                   spoken_language="Hinglish", extraction_confidence=0.9, part_evidence=sample_for("CLUTCH"))
    assert r["readback"]["blocked"] is True and r["readback"]["existing_claim"]["claim_number"] == "W-2040"


async def file_s1(client):
    sid = await open_session(client, "M-101")
    await say(client, sid, "TN 09 AB 1234 starter motor, 43,000 km, brushes worn out")
    r = await tool(client, sid, "capture_claim_details", **COMPLETE)
    await say(client, sid, "aama correct")
    r = await tool(client, sid, "submit_warranty_claim", readback_token=r["readback"]["readback_token"], mechanic_confirmed=True)
    assert r["filed"] is True
    # The recovery agent drafts the supplier recovery for the filed claim (hand-off).
    d = (await client.post("/recovery/run", json={"claim_id": r["claim_number"]})).json()
    assert d["decision"] == "RECOVER" and d["recovery_id"]
    return sid, r["claim_number"]


async def test_mechanic_can_undo_filed_claim_by_voice_with_confirmation(client):
    sid, number = await file_s1(client)
    await say(client, sid, "wrong vehicle, cancel pannunga")
    r = await tool(client, sid, "void_filed_claim", reason="wrong vehicle")
    assert r["voided"] is False and r["confirmation_required"] is True and number in r["readback_script"]
    # Confirmation flag without a fresh mechanic turn is refused.
    r = await tool(client, sid, "void_filed_claim", reason="wrong vehicle", mechanic_confirmed=True)
    assert r["voided"] is False
    await say(client, sid, "aama")
    r = await tool(client, sid, "void_filed_claim", reason="wrong vehicle", mechanic_confirmed=True)
    assert r["voided"] is True and r["recovery_cancelled"]
    claim = (await client.get(f"/claims/{number}")).json()
    assert claim["status"] == "VOIDED"
    assert claim["recovery"]["status"] == "CANCELLED"
    # Nothing left to undo, and the same claim cannot be voided twice.
    r = await tool(client, sid, "void_filed_claim", reason="again")
    assert r["voided"] is False


async def test_manager_can_void_and_mechanic_cannot_void_others(client):
    _, number = await file_s1(client)
    other = await open_session(client, "M-103")
    await say(client, other, "cancel")
    r = await tool(client, other, "void_filed_claim", reason="x", claim_number=number)
    await say(client, other, "yes")
    r = await tool(client, other, "void_filed_claim", reason="x", claim_number=number, mechanic_confirmed=True)
    assert r["voided"] is False and "own claims" in r["error"]
    r = await client.post(f"/claims/{number}/void", json={"reason": "filed against wrong job card"})
    assert r.status_code == 200 and r.json()["status"] == "VOIDED"
    assert (await client.post(f"/claims/{number}/void", json={"reason": "again"})).status_code == 409


async def test_roi_report_uses_measured_data_and_labels_assumptions(client):
    await file_s1(client)
    r = await client.get("/insights/roi", params={"claims_per_month": 5000})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["measured"]["claims_processed"] >= 4  # 3 seeded + 1 filed now
    assert body["measured"]["recoverable_identified_inr"] != "0.00"
    assert body["assumptions"]["manual_minutes_per_claim"] == 18.0
    assert float(body["unit_economics_per_claim_inr"]["total_cost"]) > 0
    assert body["projection_per_month"]["claims"] == 5000
    assert float(body["projection_per_month"]["net_benefit_labour_only_inr"]) > 0
    assert body["unit_economics_per_claim_inr"]["labour_saving_to_cost_ratio"] > 1
