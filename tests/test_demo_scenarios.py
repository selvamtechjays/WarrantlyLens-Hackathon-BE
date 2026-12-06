"""The three hackathon demo scenarios and their pass criteria, driven through the agent tool layer."""

from app.domain.part_evidence import sample_for
import pytest

pytestmark = pytest.mark.asyncio


async def open_session(client, mechanic="M-101") -> str:
    r = await client.post("/agent/sessions", json={"mechanic_code": mechanic})
    assert r.status_code == 201, r.text
    return r.json()["session_id"]


async def tool(client, sid, name, **args) -> dict:
    r = await client.post(f"/agent/sessions/{sid}/tools/{name}", json=args)
    assert r.status_code == 200, r.text
    return r.json()["result"]


async def say(client, sid, text):
    r = await client.post(f"/agent/sessions/{sid}/utterances", json={"text": text})
    assert r.status_code == 200


async def test_scenario_1_tanglish_correction_clarification_readback_and_filing(client):
    sid = await open_session(client, "M-101")
    await say(client, sid, "TN 09 AB 1234 la starter motor replace pannen, odometer 42,000, illa 43,000 km")

    r = await tool(client, sid, "capture_claim_details", vehicle_identifier="TN09AB1234", part_description="starter motor",
                   odometer_km=42000, spoken_language="Tanglish", extraction_confidence=0.9)
    assert r["resolved"]["supplier"] == "Meenakshi Auto Electricals"
    assert r["resolved"]["batch"] == "B-17"
    r = await tool(client, sid, "capture_claim_details", odometer_km=43000)
    assert r["changes"][0]["is_correction"] is True

    # Pass criterion: nothing filed with a mandatory field missing.
    r = await tool(client, sid, "prepare_claim_readback")
    assert r["ready"] is False and "failure_description" in r["missing_fields"]
    r = await tool(client, sid, "submit_warranty_claim", readback_token="x", mechanic_confirmed=True)
    assert r["filed"] is False

    await say(client, sid, "worn out")
    await tool(client, sid, "capture_claim_details", failure_description="Worn out", cause_category="PREMATURE_WEAR",
               part_evidence=sample_for("STARTER_MOTOR"))
    r = await tool(client, sid, "prepare_claim_readback")
    assert r["ready"] is True and r["facts"]["route"] == "AUTO_FILE"
    assert r["facts"]["recoverable_amount"] == "4200.00"
    token = r["readback_token"]

    # Pass criterion: filing waits for confirmation (no mechanic turn since read-back -> blocked).
    r = await tool(client, sid, "submit_warranty_claim", readback_token=token, mechanic_confirmed=True)
    assert r["filed"] is False

    await say(client, sid, "Aama, correct")
    r = await tool(client, sid, "submit_warranty_claim", readback_token=token, mechanic_confirmed=True)
    assert r["filed"] is True, r
    assert r["claim_number"] == "W-2041"
    assert r["status"] == "FILED"
    assert r["supplier_recovery"] is None  # recovery is decided by the recovery agent, not at filing
    assert r["stage"] == "AWAITING_DEALER" and "service manager" in r["confirmation_script"]

    # Dealer approves and submits to the manufacturer; the manufacturer verifies and reimburses the dealer.
    c = (await client.post("/claims/W-2041/dealer-action", json={"action": "SUBMIT"})).json()
    assert c["stage"] == "WITH_MANUFACTURER" and c["dealer_decided_by"] == "Test User"
    c = (await client.post("/claims/W-2041/manufacturer-action", json={"action": "APPROVE", "recovery_planner": "rules"})).json()
    assert c["stage"] == "REIMBURSED" and c["reimbursed_amount"] == c["claim_amount"]
    queue = (await client.get("/recovery/queue")).json()
    assert any(q["claim_id"] == "W-2041" for q in queue["claims"])

    # Hand-off: the recovery agent decides supplier recovery for the reimbursed claim.
    d = (await client.post("/recovery/run", json={"claim_id": "W-2041"})).json()
    assert (d["decision"], d["reason_code"], d["amount"]) == ("RECOVER", "COVERED_IN_WINDOW", 4200.0), d
    assert d["supplier"] == "Meenakshi Auto Electricals" and d["grounding_errors"] == []
    assert [s["stage"] for s in d["steps"]][:5] == ["Claim intake", "Vehicle history", "Vehicle history", "Find supplier", "Contract check"]
    assert d["recovery_id"] and d["review_status"] == "PENDING"

    claim = (await client.get("/claims/W-2041")).json()
    assert claim["odometer_km"] == 43000  # corrected value captured
    assert claim["batch_code"] == "B-17"

    # Supplier recovery only goes out after manager approval.
    approvals = (await client.get("/approvals", params={"request_type": "SUPPLIER_RECOVERY_APPROVAL"})).json()
    mine = next(a for a in approvals if a["claim_number"] == "W-2041")
    r = await client.post(f"/approvals/{mine['id']}/decision", json={"decision": "APPROVE", "manager_name": "Kavitha (Service Manager)"})
    assert r.status_code == 200, r.text
    recoveries = (await client.get("/recoveries", params={"status": "SUBMITTED_TO_SUPPLIER"})).json()
    assert any(rec["claim_number"] == "W-2041" and rec["supplier_reference"] for rec in recoveries)


async def test_scenario_1_correction_after_readback_invalidates_it(client):
    sid = await open_session(client)
    await tool(client, sid, "capture_claim_details", vehicle_identifier="TN09AB1234", part_description="starter motor",
               odometer_km=43000, failure_description="worn out", cause_category="PREMATURE_WEAR",
               part_evidence=sample_for("STARTER_MOTOR"))
    token = (await tool(client, sid, "prepare_claim_readback"))["readback_token"]
    await say(client, sid, "no, 44,000")
    r = await tool(client, sid, "capture_claim_details", odometer_km=44000)
    assert r["readback_invalidated"] is True
    r = await tool(client, sid, "submit_warranty_claim", readback_token=token, mechanic_confirmed=True)
    assert r["filed"] is False


async def test_scenario_2_hinglish_duplicate_is_blocked(client):
    before = (await client.get("/claims", params={"registration_number": "MH12CD5678"})).json()
    sid = await open_session(client, "M-102")
    await tool(client, sid, "capture_claim_details", vehicle_identifier="MH 12 CD 5678", part_description="clutch plate",
               odometer_km=51800, failure_description="Clutch slipping", cause_category="PREMATURE_WEAR",
               spoken_language="Hinglish", extraction_confidence=0.85, part_evidence=sample_for("CLUTCH"))
    dup = await tool(client, sid, "detect_duplicate_claim")
    assert dup["is_duplicate"] is True and dup["existing_claims"][0]["claim_number"] == "W-2040"

    r = await tool(client, sid, "prepare_claim_readback")
    assert r["blocked"] is True and r["existing_claim"]["claim_number"] == "W-2040"
    await say(client, sid, "haan file kar do")
    r = await tool(client, sid, "submit_warranty_claim", readback_token="anything", mechanic_confirmed=True)
    assert r["filed"] is False

    after = (await client.get("/claims", params={"registration_number": "MH12CD5678"})).json()
    assert len(after) == len(before)  # Pass criterion: no second claim filed


async def test_scenario_3_out_of_warranty_routed_to_manager(client):
    sid = await open_session(client, "M-103")
    await tool(client, sid, "capture_claim_details", vehicle_identifier="KA05EF9012", part_description="alternator",
               odometer_km=98500, failure_description="Not charging the battery", cause_category="ELECTRICAL_FAULT",
               spoken_language="English", extraction_confidence=0.95, part_evidence=sample_for("ELECTRICAL_CHARGING"))
    warranty = await tool(client, sid, "verify_customer_warranty")
    assert warranty["covered"] is False and "OUT_OF_WARRANTY_PERIOD" in warranty["reasons"]

    r = await tool(client, sid, "prepare_claim_readback")
    assert r["ready"] is True and r["facts"]["route"] == "MANAGER_REVIEW"
    assert (await client.post(f"/agent/sessions/{sid}/confirm")).json()["accepted"] is True
    r = await tool(client, sid, "submit_warranty_claim", readback_token=r["readback_token"], mechanic_confirmed=True)
    assert r["filed"] is True and r["status"] == "PENDING_REVIEW" and r["held_for_manager_review"] is True
    assert r["supplier_recovery"] is None  # Pass criterion: no recovery without manager approval
    claim_number = r["claim_number"]

    queue = (await client.get("/approvals")).json()
    review = next(a for a in queue if a["claim_number"] == claim_number)
    assert review["request_type"] == "CLAIM_EXCEPTION_REVIEW"
    assert "OUT_OF_WARRANTY_PERIOD" in review["reasons"]

    r = await client.post(f"/approvals/{review['id']}/decision", json={"decision": "REJECT", "manager_name": "Kavitha", "notes": "Expired"})
    assert r.status_code == 200 and r.json()["claim_status"] == "REJECTED"
    r = await client.post(f"/approvals/{review['id']}/decision", json={"decision": "APPROVE", "manager_name": "Kavitha"})
    assert r.status_code == 409  # cannot decide twice

    events = (await client.get("/dashboard/events", params={"event_type": "MECHANIC_NOTIFIED"})).json()
    assert any(claim_number in e["message"] for e in events)


async def test_dashboard_and_supplier_quality(client):
    summary = (await client.get("/dashboard/summary")).json()
    assert summary["claims"]["total"] == 4 + 14  # voice-history claims (one waiting for the manufacturer) + dealer-portal claims (incl. W-0950)
    assert summary["pending_approvals"] == 1
    report = (await client.get("/insights/supplier-quality")).json()
    mae = next(s for s in report["suppliers"] if s["supplier_code"] == "SUP-MAE")
    b17 = next(b for b in mae["batches"] if b["batch_code"] == "B-17")
    assert b17["early_failure_flag"] is True
    assert "B-17" in mae["summary_en"]
    tools = (await client.get("/agent/tools")).json()
    assert {t["name"] for t in tools["mechanic"]} >= {"capture_claim_details", "submit_warranty_claim", "evaluate_supplier_recovery"}
    assert {t["name"] for t in tools["showroom"]} == {"list_stock", "lookup_vehicle", "capture_sale", "capture_job_card",
                                                      "review_ticket", "prepare_ticket_action", "ask_mechanic", "confirm_pending",
                                                      "discard_draft"}
    assert {t["name"] for t in tools["manufacturer"]} >= {"review_dealer_claim", "prepare_claim_decision", "trace_supplier", "check_supplier_contract",
                                                             "prepare_recovery_decision", "confirm_pending", "claims_overview"}
