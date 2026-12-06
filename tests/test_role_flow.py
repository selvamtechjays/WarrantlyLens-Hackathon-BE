"""End-to-end role flow: booking, claim ticket, mechanic report, agent verdict, showroom submit,
manufacturer question loop (manufacturer -> showroom -> mechanic and back), reimbursement, supplier recovery."""

from app.domain.part_evidence import sample_for
import pytest

pytestmark = pytest.mark.asyncio


async def login(client, username, password):
    return await client.post("/auth/login", json={"username": username, "password": password}, headers={"Authorization": ""})


async def as_user(client, username, password):
    r = await login(client, username, password)
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


async def tool(client, sid, name, headers, **args):
    r = await client.post(f"/agent/sessions/{sid}/tools/{name}", json=args, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["result"]


async def say(client, sid, text, headers):
    await client.post(f"/agent/sessions/{sid}/utterances", json={"text": text}, headers=headers)


async def confirm(client, sid, headers, token):
    await say(client, sid, "yes correct", headers)
    return await tool(client, sid, "confirm_pending", headers, readback_token=token, confirmed=True)


async def test_login_and_role_guards(client):
    assert (await login(client, "showroom", "wrong")).status_code == 401
    r = await login(client, "mechanic", "mechanic@123")
    user = r.json()["user"]
    assert r.status_code == 200 and user["role"] == "mechanic" and user["mechanic_code"] == "M-101" and user["dealership"] == "DL-CHN"
    mech = {"Authorization": f"Bearer {r.json()['token']}"}
    assert (await client.get("/auth/me", headers=mech)).json()["name"] == "Murugan Selvaraj"
    assert (await client.get("/claims", headers={"Authorization": ""})).status_code == 401
    # Each role acts only for itself.
    assert (await client.post("/claims/W-2038/dealer-action", json={"action": "SUBMIT"}, headers=mech)).status_code == 403
    assert (await client.post("/claims/W-2038/manufacturer-action", json={"action": "APPROVE"}, headers=mech)).status_code == 403
    assert (await client.post("/agent/sessions", json={"kind": "showroom"}, headers=mech)).status_code == 403
    showroom = await as_user(client, "showroom", "showroom@123")
    assert (await client.post("/agent/sessions", json={"kind": "manufacturer"}, headers=showroom)).status_code == 403
    assert (await client.get("/dealerships", headers=showroom)).status_code == 403


async def test_booking_ticket_report_verdict_submit_info_loop_reimburse(client):
    showroom = await as_user(client, "showroom", "showroom@123")
    r = await client.post("/agent/sessions", json={}, headers=showroom)
    assert r.status_code == 201 and r.json()["role"] == "showroom"
    sid = r.json()["session_id"]

    # 1. "Customer Selvam booked an Aurora Sedan": a stock car of that model becomes his, warranty starts.
    stock = await tool(client, sid, "list_stock", showroom, model="Aurora Sedan")
    assert stock["count"] == 3  # only this showroom's stock
    sale = await tool(client, sid, "capture_sale", showroom, customer_name="Selvam", model="Aurora Sedan", colour="blue")
    assert sale["ready"] is True and "Midnight Blue" in sale["readback_script"]
    blocked = await tool(client, sid, "confirm_pending", showroom, readback_token=sale["readback_token"], confirmed=True)
    assert blocked["saved"] is False  # the advisor has not answered the read-back yet
    saved = await confirm(client, sid, showroom, sale["readback_token"])
    assert saved["saved"] is True and saved["customer_name"] == "Selvam" and saved["registration_number"] is None
    history = (await client.get("/showroom/vehicles", params={"view": "sold", "q": "Selvam"}, headers=showroom)).json()
    assert len(history) == 1 and history[0]["warranty_plan"] and history[0]["colour"] == "Midnight Blue"
    # The registration follows later, on the vehicle history screen.
    vin = history[0]["vin"]
    edited = (await client.patch(f"/showroom/vehicles/{vin}", json={"registration_number": "TN 01 SV 2026"}, headers=showroom)).json()
    assert edited["registration_number"] == "TN01SV2026"
    found = await tool(client, sid, "lookup_vehicle", showroom, vehicle_identifier="Selvam")
    assert found["found"] and found["vehicle"]["registration_number"] == "TN01SV2026"

    # 2. Claim ticket for a customer problem; a second open ticket is blocked.
    jc = await tool(client, sid, "capture_job_card", showroom, vehicle_identifier="TN09AB1234",
                    complaint="Starter not cranking, clicking sound", odometer_km=43000)
    assert jc["ready"] is True
    saved = await confirm(client, sid, showroom, jc["readback_token"])
    assert saved["saved"] is True and saved["job_number"] == "J-3003"
    dup = await tool(client, sid, "capture_job_card", showroom, vehicle_identifier="TN09AB1234", complaint="again")
    assert dup["blocked"] is True and dup["existing_job_card"] == "J-3003"

    # 3. The mechanic reports the failure on that ticket.
    mech = await as_user(client, "mechanic", "mechanic@123")
    r = await client.post("/agent/sessions", json={"job_number": "J-3003"}, headers=mech)
    assert r.status_code == 201, r.text
    msid = r.json()["session_id"]
    assert r.json()["draft"]["registration_number"] == "TN09AB1234"
    r = await tool(client, msid, "capture_claim_details", mech, part_description="starter motor",
                   failure_description="Worn out brushes", cause_category="PREMATURE_WEAR", spoken_language="Tanglish",
                   part_evidence=sample_for("STARTER_MOTOR"))
    await say(client, msid, "aama correct", mech)
    filed = await tool(client, msid, "submit_warranty_claim", mech, readback_token=r["readback"]["readback_token"], mechanic_confirmed=True)
    assert filed["filed"] is True and filed["stage"] == "AWAITING_DEALER"
    number = filed["claim_number"]

    # 4. Agent analysis: free under warranty, eligible to submit. The showroom submits by voice.
    review = await tool(client, sid, "review_ticket", showroom, ticket_ref="J-3003")
    assert review["ticket"]["claim_number"] == number and review["ticket"]["verdict"] == "WARRANTY"
    act = await tool(client, sid, "prepare_ticket_action", showroom, ticket_ref=number, action="SUBMIT")
    done = await confirm(client, sid, showroom, act["readback_token"])
    assert done["saved"] is True and done["stage"] == "WITH_MANUFACTURER"
    c = (await client.get(f"/claims/{number}", headers=showroom)).json()
    assert c["supplier_name"] is None and c["batch_code"] is None  # supplier and batch are the manufacturer's information

    # 5. Manufacturer needs more information -> showroom asks the mechanic -> mechanic answers -> showroom answers.
    oem = await as_user(client, "manufacturer", "oem@123")
    c = (await client.post(f"/claims/{number}/manufacturer-action", json={"action": "ASK_DEALER"}, headers=oem))
    assert c.status_code == 422  # a question needs text
    c = (await client.post(f"/claims/{number}/manufacturer-action",
                           json={"action": "ASK_DEALER", "note": "Was the starter ever removed before?"}, headers=oem)).json()
    assert c["stage"] == "INFO_FROM_DEALER" and c["supplier_name"] == "Meenakshi Auto Electricals"
    c = (await client.post(f"/claims/{number}/dealer-action",
                           json={"action": "ASK_MECHANIC", "note": "Manufacturer asks: was the starter removed before?"}, headers=showroom)).json()
    assert c["stage"] == "INFO_FROM_MECHANIC"
    lst = await tool(client, msid, "list_info_requests", mech)
    assert lst["count"] == 1 and lst["requests"][0]["claim_number"] == number
    ans = await tool(client, msid, "prepare_info_answer", mech, claim_number=number, answer="No, original fitment, seals intact")
    await say(client, msid, "yes send", mech)
    sent = await tool(client, msid, "send_info_answer", mech, readback_token=ans["readback_token"], confirmed=True)
    assert sent["sent"] is True and sent["stage"] == "INFO_FROM_DEALER"
    c = (await client.post(f"/claims/{number}/dealer-action",
                           json={"action": "ANSWER", "note": "Original fitment, never removed (mechanic checked seals)."}, headers=showroom)).json()
    assert c["stage"] == "WITH_MANUFACTURER" and len(c["info_thread"]) == 4

    # 6. By voice, the manufacturer verifies the claim and reimburses the dealer...
    osid = (await client.post("/agent/sessions", json={}, headers=oem)).json()["session_id"]
    nxt = await tool(client, osid, "review_dealer_claim", oem)
    assert nxt["claim_number"] == "W-2037" and number in nxt["waiting"]  # seeded claim waiting first, then this one
    rv = await tool(client, osid, "review_dealer_claim", oem, claim_number=number)
    assert rv["claim_number"] == number and rv["recommendation"] == "APPROVE" and len(rv["checks"]) == 7  # 6 contract checks + showroom
    early = await tool(client, osid, "trace_supplier", oem, claim_number=number)
    assert "after the dealer is reimbursed" in early["error"]
    dec = await tool(client, osid, "prepare_claim_decision", oem, claim_number=number, action="APPROVE")
    blocked = await tool(client, osid, "confirm_pending", oem, readback_token=dec["readback_token"], confirmed=True)
    assert blocked["saved"] is False  # the manager has not answered the read-back yet
    done = await confirm(client, osid, oem, dec["readback_token"])
    assert done["saved"] is True and done["stage"] == "REIMBURSED"
    c = (await client.get(f"/claims/{number}", headers=oem)).json()
    assert c["oem_decided_by"] == "Kavitha Raman" and c["reimbursed_amount"] == c["claim_amount"]

    # ...then works the supplier recovery step by step: trace, contract, decide.
    tr = await tool(client, osid, "trace_supplier", oem, claim_number=number)
    assert tr["supplier"] == "Meenakshi Auto Electricals" and tr["batch_code"] and not tr["already_recovered"]
    ct = await tool(client, osid, "check_supplier_contract", oem, claim_number=number)
    assert ct["status"] == "COVERED" and ct["recommendation"]["decision"] == "RECOVER" and ct["amount_owed"] > 0
    rd = await tool(client, osid, "prepare_recovery_decision", oem, claim_number=number, decision="RECOVER")
    sent = await confirm(client, osid, oem, rd["readback_token"])
    assert sent["saved"] is True and sent["recovery_number"] and sent["review"] == "CONFIRMED"
    q = (await client.get("/recovery/queue", headers=oem)).json()
    row = next(x for x in q["claims"] if x["claim_id"] == number)
    assert row["decision"]["planner"] == "voice" and row["decision"]["review_status"] == "CONFIRMED"

    # 7. Each role's dashboard and the manufacturer agent see it.
    assert (await client.get("/dashboard/role", headers=mech)).json()["services_done"] >= 1
    sd = (await client.get("/dashboard/role", headers=showroom)).json()
    assert sd["reimbursed"] > 0 and sd["in_stock"] == 6
    od = (await client.get("/dashboard/role", headers=oem)).json()
    assert {d["code"] for d in od["dealerships"]} == {"DL-CHN", "DL-BLR", "DL-PUN", "DL-HYD"}
    detail = await tool(client, osid, "claim_detail", oem, claim_number=number)
    assert detail["stage"] == "REIMBURSED" and detail["dealership"] == "Chennai Central Motors"

    # 8. The money loop closes: the recovery waits in that supplier's portal (only there), the supplier pays,
    #    and the manufacturer's ledger moves it from 'waiting for payment' to 'paid'. Spoken numbers without the hyphen resolve.
    mae = next(r for r in od["suppliers"] if r["code"] == "SUP-MAE")
    assert mae["owed_count"] >= 1 and mae["owed"] >= ct["amount_owed"]
    kaveri = await as_user(client, "kaveri", "supplier@123")
    assert sent["recovery_number"] not in {r["recovery_number"] for r in (await client.get("/supplier/recoveries", headers=kaveri)).json()}
    meenakshi = await as_user(client, "supplier", "supplier@123")
    assert sent["recovery_number"] in {r["recovery_number"] for r in (await client.get("/supplier/recoveries", headers=meenakshi)).json()}
    paid = (await client.post(f"/supplier/recoveries/{sent['recovery_number']}/respond", json={"action": "ACCEPT", "payment_reference": "UTR-1"},
                              headers=meenakshi)).json()
    assert paid["status"] == "RECOVERED"
    od2 = (await client.get("/dashboard/role", headers=oem)).json()
    assert od2["supplier_paid"] == od["supplier_paid"] + ct["amount_owed"] and od2["supplier_owed"] == od["supplier_owed"] - ct["amount_owed"]
    acct = next(r for r in (await client.get("/suppliers/accounts", headers=oem)).json() if r["code"] == "SUP-MAE")
    assert acct["paid_count"] == mae["paid_count"] + 1
    spoken = await tool(client, osid, "claim_detail", oem, claim_number=number.replace("-", ""))
    assert spoken["stage"] == "REIMBURSED"


async def test_not_covered_claim_closes_as_customer_pay(client):
    showroom = await as_user(client, "showroom", "showroom@123")
    mech = await as_user(client, "mechanic", "mechanic@123")
    sid = (await client.post("/agent/sessions", json={"job_number": "J-3001"}, headers=mech)).json()["session_id"]
    r = await tool(client, sid, "capture_claim_details", mech, part_description="alternator",
                   failure_description="Not charging", cause_category="ELECTRICAL_FAULT",
                   part_evidence=sample_for("ELECTRICAL_CHARGING"))
    assert r["readback"]["facts"]["verdict"] == "CUSTOMER_PAY"
    await say(client, sid, "yes", mech)
    filed = await tool(client, sid, "submit_warranty_claim", mech, readback_token=r["readback"]["readback_token"], mechanic_confirmed=True)
    number = filed["claim_number"]
    c = (await client.get(f"/claims/{number}", headers=showroom)).json()
    assert c["verdict"] == "CUSTOMER_PAY" and c["verdict_reasons"]
    # Not covered by the warranty terms: cannot be submitted; the customer pays.
    assert (await client.post(f"/claims/{number}/dealer-action", json={"action": "SUBMIT", "note": "x"}, headers=showroom)).status_code == 422
    c = (await client.post(f"/claims/{number}/dealer-action", json={"action": "CUSTOMER_PAY"}, headers=showroom)).json()
    assert c["stage"] == "CUSTOMER_PAY"
    jobs = (await client.get("/job-cards", headers=showroom)).json()
    assert next(j for j in jobs if j["job_number"] == "J-3001")["status"] == "CLOSED"
    pending = (await client.get("/approvals", headers=showroom)).json()
    assert number not in [a["claim_number"] for a in pending]
