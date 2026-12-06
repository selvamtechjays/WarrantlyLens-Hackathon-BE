"""Validates batch-traceability queries against the known seeded build records."""

from app.domain.part_evidence import sample_for
import pytest

from app.services.performance_metrics import percentile

pytestmark = pytest.mark.asyncio

# Vehicles seeded with starter motor batch B-17 (ground truth).
B17_VEHICLES = {
    "TN09AB1234", "TN10JK7788", "TN07LM2244", "TN38BK4471", "TN11AC2208", "MH14GT2290", "TS09EQ6631", "TN09CZ3012",
}


async def test_forward_trace_batch_b17(client):
    r = await client.get("/traceability/batches/B-17")
    assert r.status_code == 200, r.text
    t = r.json()
    assert t["part"]["part_number"] == "STM-1102"
    assert t["supplier"]["code"] == "SUP-MAE"
    assert t["vehicles_fitted"] == len(B17_VEHICLES)
    fitted = {f["registration_number"] for f in t["failures"]} | {v["registration_number"] for v in t["at_risk_vehicles"]}
    assert fitted == B17_VEHICLES
    assert {f["claim_number"] for f in t["failures"]} == {"W-2038", "W-2039"}
    assert t["vehicles_failed"] == 2
    assert t["failure_rate"] == round(2 / 8, 4)
    assert t["other_batches_failure_rate"] == 0.0
    assert len(t["at_risk_vehicles"]) == 6
    # Recovery totals: W-2038 submitted, W-2039 pending (4200 each).
    assert t["recovery_totals"]["SUBMITTED_TO_SUPPLIER"] == "4200.00"
    assert t["recovery_totals"]["PENDING_APPROVAL"] == "4200.00"


async def test_new_claim_moves_vehicle_from_at_risk_to_failed(client):
    sid = (await client.post("/agent/sessions", json={"mechanic_code": "M-101"})).json()["session_id"]
    call = lambda name, **a: client.post(f"/agent/sessions/{sid}/tools/{name}", json=a)
    await call("capture_claim_details", vehicle_identifier="TN09AB1234", part_description="starter motor",
               odometer_km=43000, failure_description="worn out", cause_category="PREMATURE_WEAR",
               part_evidence=sample_for("STARTER_MOTOR"))
    token = (await call("prepare_claim_readback")).json()["result"]["readback_token"]
    await client.post(f"/agent/sessions/{sid}/utterances", json={"text": "yes"})
    assert (await call("submit_warranty_claim", readback_token=token, mechanic_confirmed=True)).json()["result"]["filed"]

    t = (await client.get("/traceability/batches/B-17")).json()
    assert t["vehicles_failed"] == 3
    assert "TN09AB1234" in {f["registration_number"] for f in t["failures"]}
    assert "TN09AB1234" not in {v["registration_number"] for v in t["at_risk_vehicles"]}


async def test_batch_summary_ranks_b17_worst_and_other_batches_clean(client):
    rows = (await client.get("/traceability/batches", params={"part_number": "STM-1102"})).json()
    assert rows[0]["batch_code"] == "B-17"
    by_batch = {r["batch_code"]: r for r in rows}
    assert by_batch["B-21"]["vehicles_failed"] == 0
    assert by_batch["B-17"]["vehicles_fitted"] + by_batch["B-21"]["vehicles_fitted"] == 39  # every seeded vehicle (30 sold + 9 unsold stock) has one starter


async def test_reverse_trace_from_spoken_part(client):
    t = (await client.get("/traceability/vehicles/TN 09 AB 1234", params={"part": "self motor"})).json()
    assert t["part_number"] == "STM-1102" and t["batch_code"] == "B-17"
    assert t["supplier"]["code"] == "SUP-MAE"
    assert t["supplier_contract"]["contract_number"] == "SC-MAE-STR-01"
    t = (await client.get("/traceability/vehicles/MH12CD5678", params={"part": "क्लच प्लेट"})).json()
    assert t["batch_code"] == "C-09" and t["claims"][0]["claim_number"] == "W-2040"
    assert (await client.get("/traceability/batches/NOPE")).status_code == 404


async def test_performance_report_shape(client):
    perf = (await client.get("/dashboard/performance")).json()
    assert {"turn_latency_ms", "tool_latency_ms", "cost_per_claim_inr", "seconds_to_file_claim"} <= set(perf)


async def test_percentile():
    assert percentile([100, 200, 300, 400], 50) == 250.0
    assert percentile([5], 95) == 5.0
    assert percentile([], 50) is None
