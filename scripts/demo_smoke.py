"""Run the three demo scenarios against a running server through the agent tool API.

Usage:  python -m scripts.demo_smoke [base_url]      (default http://127.0.0.1:8000)
Run `python -m scripts.init_db --reset` first for deterministic claim numbers.
"""

import sys

import httpx

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000") + "/api/v1"
c = httpx.Client(base_url=BASE, timeout=30)


def session(mechanic):
    return c.post("/agent/sessions", json={"mechanic_code": mechanic}).raise_for_status().json()["session_id"]


def tool(sid, name, **args):
    return c.post(f"/agent/sessions/{sid}/tools/{name}", json=args).raise_for_status().json()["result"]


def say(sid, text):
    c.post(f"/agent/sessions/{sid}/utterances", json={"text": text}).raise_for_status()


def check(label, ok):
    print(("PASS " if ok else "FAIL ") + label)
    return ok


results = []

# Scenario 1
sid = session("M-101")
say(sid, "TN 09 AB 1234 starter motor replace pannen, odometer 42,000 illa 43,000")
tool(sid, "capture_claim_details", vehicle_identifier="TN09AB1234", part_description="starter motor", odometer_km=42000, spoken_language="Tanglish", extraction_confidence=0.9)
tool(sid, "capture_claim_details", odometer_km=43000)
r = tool(sid, "prepare_claim_readback")
results.append(check("S1 read-back refused while cause missing", r.get("ready") is False))
say(sid, "worn out")
tool(sid, "capture_claim_details", failure_description="Worn out", cause_category="PREMATURE_WEAR")
r = tool(sid, "prepare_claim_readback")
token = r["readback_token"]
results.append(check("S1 filing blocked before mechanic confirms", tool(sid, "submit_warranty_claim", readback_token=token, mechanic_confirmed=True)["filed"] is False))
say(sid, "aama correct")
r = tool(sid, "submit_warranty_claim", readback_token=token, mechanic_confirmed=True)
results.append(check(f"S1 filed {r.get('claim_number')} recoverable {r.get('supplier_recovery', {}).get('recoverable_amount')}",
                     r["filed"] and r["status"] == "FILED" and r["supplier_recovery"]["recoverable_amount"] == "4200.00"))
claim = c.get(f"/claims/{r['claim_number']}").json()
results.append(check(f"S1 corrected odometer stored ({claim['odometer_km']})", claim["odometer_km"] == 43000))

# Scenario 2
before = len(c.get("/claims", params={"registration_number": "MH12CD5678"}).json())
sid = session("M-102")
tool(sid, "capture_claim_details", vehicle_identifier="MH12CD5678", part_description="clutch plate", odometer_km=51800, failure_description="Clutch slipping", cause_category="PREMATURE_WEAR", spoken_language="Hinglish", extraction_confidence=0.85)
r = tool(sid, "prepare_claim_readback")
results.append(check(f"S2 duplicate of {r.get('existing_claim', {}).get('claim_number')} blocked", r.get("blocked") is True))
after = len(c.get("/claims", params={"registration_number": "MH12CD5678"}).json())
results.append(check("S2 no second claim filed", before == after))

# Scenario 3
sid = session("M-103")
tool(sid, "capture_claim_details", vehicle_identifier="KA05EF9012", part_description="alternator", odometer_km=98500, failure_description="Not charging", cause_category="ELECTRICAL_FAULT", spoken_language="English", extraction_confidence=0.95)
r = tool(sid, "prepare_claim_readback")
c.post(f"/agent/sessions/{sid}/confirm").raise_for_status()
r = tool(sid, "submit_warranty_claim", readback_token=r["readback_token"], mechanic_confirmed=True)
results.append(check(f"S3 {r['claim_number']} held for manager review, no recovery", r["status"] == "PENDING_REVIEW" and r["supplier_recovery"] is None))
queue = c.get("/approvals").json()
review = next(a for a in queue if a["claim_number"] == r["claim_number"])
d = c.post(f"/approvals/{review['id']}/decision", json={"decision": "APPROVE", "manager_name": "Service Manager"}).json()
results.append(check(f"S3 manager approved -> claim {d['claim_status']}", d["claim_status"] == "FILED"))

s = c.get("/dashboard/summary").json()
print("Dashboard:", s["claims"], "recoverable:", s["supplier_recovery"]["amount_recoverable"], "pending approvals:", s["pending_approvals"])
print(f"\n{sum(results)}/{len(results)} checks passed")
sys.exit(0 if all(results) else 1)
