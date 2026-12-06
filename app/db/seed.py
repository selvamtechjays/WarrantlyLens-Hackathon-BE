"""Synthetic demo data. All names, numbers and amounts are fictional.

Dates are relative to today so the demo scenarios behave the same on any day:
  * Scenario 1 (Tanglish, auto-file + recovery): TN09AB1234 starter motor, batch B-17
  * Scenario 2 (Hinglish, duplicate blocked):    MH12CD5678 clutch plate, already claimed 20 days ago (W-2040)
  * Scenario 3 (out of warranty -> manager):     KA05EF9012 alternator, sold 40 months ago
  * Bonus: batch B-17 starter motors already failed early on TN10JK7788 and TN07LM2244
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain import part_evidence
from app.db.base import Base, utcnow
from app.domain.rules import add_months, money
from app.core.auth import hash_password
from app.models import (
    ApprovalRequest,
    Dealership,
    DocumentSequence,
    JobCard,
    User,
    Mechanic,
    Part,
    Supplier,
    SupplierContract,
    SupplierRecovery,
    Vehicle,
    VehicleComponent,
    WarrantyClaim,
    WarrantyPolicy,
)
from app.models.enums import ApprovalStatus, ApprovalType, CauseCategory, ClaimStatus, RecoveryStatus
from app.services.sequences import CLAIM_SEQUENCE, JOB_CARD_SEQUENCE, RECOVERY_REFERENCE_SEQUENCE, RECOVERY_SEQUENCE

# Dealerships of Aurora Motors. Vehicles are assigned by registration state; the dealer-portal
# two-wheeler claims belong to the Hyderabad dealer.
DEALERSHIPS = [
    # code, name, city, contact, phone, registration prefixes
    ("DL-CHN", "Chennai Central Motors", "Chennai", "Arun Prakash", "+91 44 4000 1200", ("TN", "PY", "KL")),
    ("DL-BLR", "Bengaluru Auto Hub", "Bengaluru", "Deepak Shetty", "+91 80 4100 2200", ("KA", "AP", "TS")),
    ("DL-PUN", "Pune Highway Motors", "Pune", "Sneha Joshi", "+91 20 4200 3300", ("MH", "DL", "UP")),
    ("DL-HYD", "Hyderabad Two Wheels", "Hyderabad", "Farhan Ali", "+91 40 4300 4400", ()),
]

# Prototype logins, shown on the login page. One user per role.
DEMO_USERS = [
    # username, password, role, display name, title, mechanic code, dealership
    ("showroom", "showroom@123", "showroom", "Arun Prakash", "Service Manager, Chennai Central Motors", None, "DL-CHN"),
    ("mechanic", "mechanic@123", "mechanic", "Murugan Selvaraj", "Senior Technician, Chennai Central Motors", "M-101", "DL-CHN"),
    ("manufacturer", "oem@123", "manufacturer", "Kavitha Raman", "Warranty Lead, Aurora Motors", None, None),
    ("supplier", "supplier@123", "supplier", "Senthil Kumar", "Quality Head, Meenakshi Auto Electricals", None, None),
]
SUPPLIER_LOGINS = [
    # username, display name, supplier code (password supplier@123)
    ("kaveri", "Ravi Gowda", "SUP-KCS"), ("shakti", "Amit Verma", "SUP-STS"),
    ("deccan", "Lakshmi Rao", "SUP-DBC"), ("nilgiri", "Joseph Mathew", "SUP-NFS"),
]
SUPPLIER_USERS = {"supplier": "SUP-MAE", **{u: code for u, _, code in SUPPLIER_LOGINS}}

# The mechanic's answers to the supplier's part checks, for the seeded claims.
SEEDED_EVIDENCE = {
    "W-2037": {"leak_location": "Pump shaft seal", "coolant": "Correct coolant, level was low from the leak", "overheating": "No",
               "symptom": "Coolant warning light, drops under the car"},
    "W-2038": {"symptom": "No crank, clicking", "failure_mode": "Brushes", "battery_voltage": "12.6 V", "seal_intact": "Yes"},
    "W-2039": {"symptom": "Clicking only", "failure_mode": "Solenoid", "battery_voltage": "12.5 V", "seal_intact": "Yes"},
    "W-2040": {"symptom": "Slipping on slopes", "lining_mm": "0.8", "oil_contamination": "No", "usage": "City use, no towing"},
}

# Unsold showroom stock: build record exists, no customer, no registration, no warranty until it is sold.
STOCK_SPECS = [
    # VIN, model, variant, colour, dealership
    ("MA1AURSED25N01201", "Aurora Sedan", "1.5 VX", "Pearl White", "DL-CHN"),
    ("MA1AURSED25N01203", "Aurora Sedan", "1.5 ZX", "Midnight Blue", "DL-CHN"),
    ("MA1AURSED25N01204", "Aurora Sedan", "1.2 LX", "Silver", "DL-CHN"),
    ("MA1VISSUV25N01202", "Vistara SUV", "2.0 Diesel", "Graphite Grey", "DL-CHN"),
    ("MA1VISSUV25N01205", "Vistara SUV", "2.0 Petrol AT", "Deep Red", "DL-CHN"),
    ("MA1COMHAT25N01206", "Comet Hatch", "1.2 S", "Sunburst Yellow", "DL-CHN"),
    ("MA1COMHAT25N01207", "Comet Hatch", "1.0 E", "Pearl White", "DL-CHN"),
    ("MA1AURSED25N01208", "Aurora Sedan", "1.5 VX", "Silver", "DL-BLR"),
    ("MA1VISSUV25N01209", "Vistara SUV", "2.0 Diesel", "Pearl White", "DL-PUN"),
]

LABOUR_RATE = Decimal("1000.00")

# Wider fleet: gives batch traceability realistic denominators and gives each eval case its own vehicle.
# (registration, VIN, model, variant, months since sale, last odometer, batch overrides, customer)
FLEET_SPECS = [
    ("TN38BK4471", "MA1COMHAT24B17101", "Comet Hatch", "1.2 S", 9, 18200, {"STARTER": "B-17"}, "Arun Prakash"),
    ("TN11AC2208", "MA1AURSED24B17102", "Aurora Sedan", "1.5 VX", 14, 31000, {"STARTER": "B-17"}, "Meena Sundar"),
    ("TN45DZ9130", "MA1VISSUV23B21103", "Vistara SUV", "2.0 Diesel", 20, 47500, {}, "Rajesh Iyer"),
    ("TN66FA0042", "MA1COMHAT25A12104", "Comet Hatch", "1.2 S", 6, 9800, {"ALTERNATOR": "A-12"}, "Divya Raman"),
    ("TN19QR5521", "MA1AURSED23C09105", "Aurora Sedan", "1.5 ZX", 25, 58300, {"CLUTCH": "C-09"}, "Karthik Balaji"),
    ("TN02MX7714", "MA1VISSUV24W14106", "Vistara SUV", "2.0 Petrol", 17, 39900, {}, "Nirmala Devi"),
    ("KA03MN6620", "MA1AURSED24F05107", "Aurora Sedan", "1.2 LX", 11, 26400, {}, "Pradeep Rao"),
    ("KA51ZP1188", "MA1VISSUV22C11108", "Vistara SUV", "2.0 Diesel", 31, 71000, {}, "Shalini Hegde"),
    ("KA01HG3307", "MA1COMHAT22B21109", "Comet Hatch", "1.0 E", 42, 88000, {}, "Manjunath K"),
    ("MH01AB7766", "MA1VISSUV24A08110", "Vistara SUV", "2.0 Petrol AT", 15, 33300, {}, "Sanjay Patil"),
    ("MH14GT2290", "MA1AURSED23B17111", "Aurora Sedan", "1.5 VX", 22, 52100, {"STARTER": "B-17"}, "Pooja Kulkarni"),
    ("MH43BC5009", "MA1COMHAT25P30112", "Comet Hatch", "1.2 S", 8, 12750, {}, "Imran Shaikh"),
    ("DL3CAF4521", "MA1VISSUV24E02113", "Vistara SUV", "2.0 Diesel AT", 19, 41800, {}, "Neha Malhotra"),
    ("DL8CX9902", "MA1AURSED24C09114", "Aurora Sedan", "1.2 LX", 12, 27600, {"CLUTCH": "C-09"}, "Amit Sharma"),
    ("UP16BT3345", "MA1COMHAT23W14115", "Comet Hatch", "1.2 S", 27, 64200, {}, "Ritu Singh"),
    ("UP32KL8080", "MA1VISSUV22A08116", "Vistara SUV", "2.0 Diesel", 38, 79500, {}, "Vikas Yadav"),
    ("TS09EQ6631", "MA1AURSED24B17117", "Aurora Sedan", "1.5 VX", 10, 21900, {"STARTER": "B-17"}, "Srinivas Reddy"),
    ("TS07HJ1204", "MA1COMHAT24F05118", "Comet Hatch", "1.0 E", 16, 35400, {}, "Swathi Goud"),
    ("AP28DK4410", "MA1VISSUV23B21119", "Vistara SUV", "2.0 Petrol", 23, 55000, {}, "Ravi Teja"),
    ("KL07CB8823", "MA1AURSED24A08120", "Aurora Sedan", "1.2 LX", 13, 29700, {}, "Anjali Menon"),
    ("KL41F5567", "MA1COMHAT25C11121", "Comet Hatch", "1.2 S", 5, 7300, {}, "Joseph Thomas"),
    ("TN09CZ3012", "MA1AURSED24B17122", "Aurora Sedan", "1.5 ZX", 18, 44000, {"STARTER": "B-17"}, "Gayathri S"),
    ("TN30AA7090", "MA1VISSUV22C11123", "Vistara SUV", "2.0 Diesel", 29, 69800, {}, "Senthil Murugan"),
    ("PY01BG2255", "MA1COMHAT23W14124", "Comet Hatch", "1.2 S", 21, 49900, {}, "Lourdes Mary"),
]


async def clear_all(db: AsyncSession) -> None:
    for table in reversed(Base.metadata.sorted_tables):
        await db.execute(delete(table))
    await db.commit()


async def ensure_supplier_logins(db: AsyncSession) -> int:
    """Add any missing supplier login (idempotent), so a database seeded earlier gets them too."""
    suppliers = {s.code: s for s in (await db.execute(select(Supplier))).scalars()}
    have = set((await db.execute(select(User.username))).scalars())
    added = 0
    for username, name, code in SUPPLIER_LOGINS:
        if username in have or code not in suppliers:
            continue
        db.add(User(username=username, password_hash=hash_password("supplier@123"), role="supplier", display_name=name,
                    title=f"Quality Head, {suppliers[code].name}", supplier_id=suppliers[code].id))
        added += 1
    await db.commit()
    return added


async def seed_demo_data(db: AsyncSession) -> dict:
    today = date.today()

    # ------------------------------------------------------------------ dealerships
    dealers = {code: Dealership(code=code, name=name, city=city, contact_name=contact, phone=phone)
               for code, name, city, contact, phone, _ in DEALERSHIPS}
    db.add_all(dealers.values())
    await db.flush()

    def dealer_for(reg: str) -> Dealership | None:
        return next((dealers[c] for c, *_rest, prefixes in DEALERSHIPS if reg[:2] in prefixes), None)

    # ------------------------------------------------------------------ suppliers
    suppliers = {
        "SUP-MAE": Supplier(code="SUP-MAE", name="Meenakshi Auto Electricals", preferred_language="Tamil", contact_email="quality@mae.example"),
        "SUP-STS": Supplier(code="SUP-STS", name="Shakti Transmission Systems", preferred_language="Hindi", contact_email="quality@sts.example"),
        "SUP-DBC": Supplier(code="SUP-DBC", name="Deccan Brake Components", preferred_language="English", contact_email="quality@dbc.example"),
        "SUP-NFS": Supplier(code="SUP-NFS", name="Nilgiri Fuel & Electronics", preferred_language="English", contact_email="quality@nfs.example"),
        "SUP-KCS": Supplier(code="SUP-KCS", name="Kaveri Cooling Systems", preferred_language="Kannada", contact_email="quality@kcs.example"),
    }
    db.add_all(suppliers.values())

    # ------------------------------------------------------------------ parts
    parts = {
        "STARTER": Part(part_number="STM-1102", name="Starter motor", category="STARTER_MOTOR", unit_cost=Decimal("3500.00"), standard_labour_hours=Decimal("1.0"),
                        aliases=["starter motor", "starter", "self motor", "self starter", "selfu", "self", "स्टार्टर", "ஸ்டார்ட்டர்", "செல்ஃப் மோட்டார்"]),
        "ALTERNATOR": Part(part_number="ALT-2210", name="Alternator", category="ELECTRICAL_CHARGING", unit_cost=Decimal("6200.00"), standard_labour_hours=Decimal("1.5"),
                           aliases=["alternator", "dynamo", "charging unit", "अल्टरनेटर", "ஆல்டர்னேட்டர்"]),
        "CLUTCH": Part(part_number="CLP-3305", name="Clutch plate", category="CLUTCH", unit_cost=Decimal("2800.00"), standard_labour_hours=Decimal("2.5"),
                       aliases=["clutch plate", "clutch", "clutch disc", "क्लच प्लेट", "क्लच", "கிளட்ச்"]),
        "BRAKE": Part(part_number="BRP-4410", name="Front brake pads", category="BRAKES", unit_cost=Decimal("1600.00"), standard_labour_hours=Decimal("0.8"),
                      aliases=["brake pad", "brake pads", "front brake", "pads", "ब्रेक पैड", "பிரேக்"]),
        "FUELPUMP": Part(part_number="FPM-5520", name="Fuel pump module", category="FUEL_SYSTEM", unit_cost=Decimal("7400.00"), standard_labour_hours=Decimal("1.2"),
                         aliases=["fuel pump", "petrol pump", "diesel pump", "pump module", "फ्यूल पंप"]),
        "ECU": Part(part_number="ECU-6630", name="Engine control unit", category="ELECTRONICS", unit_cost=Decimal("28500.00"), standard_labour_hours=Decimal("1.0"),
                    aliases=["ecu", "engine control unit", "ecm", "computer box", "brain box"]),
        "WATERPUMP": Part(part_number="WPM-7740", name="Water pump", category="COOLING", unit_cost=Decimal("3100.00"), standard_labour_hours=Decimal("1.8"),
                          aliases=["water pump", "coolant pump", "वॉटर पंप"]),
    }
    db.add_all(parts.values())
    await db.flush()

    # ------------------------------------------------------------------ supplier contracts
    contract_from, contract_to = today - timedelta(days=365 * 6), today + timedelta(days=365 * 2)
    contract_specs = [
        ("SC-MAE-STR-01", "SUP-MAE", "STARTER_MOTOR", 36, 80000, 100, 70, 60),
        ("SC-MAE-ALT-01", "SUP-MAE", "ELECTRICAL_CHARGING", 36, 80000, 100, 50, 60),
        ("SC-STS-CLU-01", "SUP-STS", "CLUTCH", 24, 50000, 80, 50, 45),
        ("SC-DBC-BRK-01", "SUP-DBC", "BRAKES", 12, 20000, 100, 0, 30),
        ("SC-NFS-FUE-01", "SUP-NFS", "FUEL_SYSTEM", 36, 100000, 100, 60, 60),
        ("SC-NFS-ECU-01", "SUP-NFS", "ELECTRONICS", 48, 120000, 100, 100, 90),
        ("SC-KCS-COO-01", "SUP-KCS", "COOLING", 36, 80000, 100, 50, 60),
    ]
    contracts: dict[tuple, SupplierContract] = {}
    for number, sup, category, months, km, part_pct, lab_pct, window in contract_specs:
        contract = contracts[(suppliers[sup].id, category)] = SupplierContract(
                contract_number=number, supplier_id=suppliers[sup].id, part_category=category, coverage_months=months,
                coverage_km=km, part_recovery_pct=Decimal(part_pct), labour_recovery_pct=Decimal(lab_pct),
                claim_window_days=window, excluded_causes=[CauseCategory.ACCIDENT_DAMAGE.value, CauseCategory.MISUSE.value],
                evidence_required=part_evidence.for_category(category),
                valid_from=contract_from, valid_to=contract_to,
        )
        db.add(contract)

    # ------------------------------------------------------------------ mechanics
    mechanics = {
        "M-101": Mechanic(employee_code="M-101", full_name="Murugan Selvaraj", workshop="Chennai Central Service", preferred_language="Tamil"),
        "M-102": Mechanic(employee_code="M-102", full_name="Rahul Verma", workshop="Chennai Central Service", preferred_language="Hindi"),
        "M-103": Mechanic(employee_code="M-103", full_name="Priya Nair", workshop="Chennai Central Service", preferred_language="English"),
    }
    db.add_all(mechanics.values())

    # ------------------------------------------------------------------ vehicles + build records
    default_batches = {"STARTER": "B-21", "ALTERNATOR": "A-08", "CLUTCH": "C-11", "BRAKE": "P-30", "FUELPUMP": "F-05", "ECU": "E-02", "WATERPUMP": "W-14"}
    part_supplier = {"STARTER": "SUP-MAE", "ALTERNATOR": "SUP-MAE", "CLUTCH": "SUP-STS", "BRAKE": "SUP-DBC", "FUELPUMP": "SUP-NFS", "ECU": "SUP-NFS", "WATERPUMP": "SUP-KCS"}

    vehicle_specs = [
        # reg, vin, model, months since sale, last odometer, batch overrides, customer
        ("TN09AB1234", "MA1AURSED24B17001", "Aurora Sedan", "1.5 VX", 13, 38500, {"STARTER": "B-17"}, "K. Ramesh"),
        ("MH12CD5678", "MA1VISSUV23C09002", "Vistara SUV", "2.0 Diesel", 18, 51200, {"CLUTCH": "C-09"}, "Anita Deshmukh"),
        ("KA05EF9012", "MA1AURSED22A08003", "Aurora Sedan", "1.2 LX", 40, 96000, {}, "Suresh Gowda"),
        ("TN22GH3456", "MA1VISSUV24E02004", "Vistara SUV", "2.0 Petrol AT", 8, 14800, {}, "Fathima Begum"),
        ("TN10JK7788", "MA1AURSED24B17005", "Aurora Sedan", "1.5 VX", 11, 22000, {"STARTER": "B-17"}, "Vignesh Kumar"),
        ("TN07LM2244", "MA1AURSED24B17006", "Aurora Sedan", "1.5 ZX", 12, 25500, {"STARTER": "B-17"}, "Lakshmi Priya"),
        *FLEET_SPECS,
    ]
    vehicles: dict[str, Vehicle] = {}
    components: dict[tuple[str, str], VehicleComponent] = {}
    for idx, (reg, vin, model, variant, months, odo, overrides, customer) in enumerate(vehicle_specs, start=1):
        sale_date = add_months(today, -months)
        build_date = sale_date - timedelta(days=30)
        vehicle = Vehicle(
            vin=vin, registration_number=reg, model=model, variant=variant, build_date=build_date,
            sale_date=sale_date, customer_name=customer, last_recorded_odometer_km=odo,
            dealership_id=dealer_for(reg).id if dealer_for(reg) else None,
        )
        db.add(vehicle)
        await db.flush()
        vehicles[reg] = vehicle
        db.add(WarrantyPolicy(
            vehicle_id=vehicle.id, plan_name="Standard 3 years / 100,000 km", start_date=sale_date,
            duration_months=36, km_limit=100000, excluded_part_categories=["BRAKES"],
        ))
        for key, part in parts.items():
            batch = overrides.get(key, default_batches[key])
            comp = VehicleComponent(
                vehicle_id=vehicle.id, part_id=part.id, supplier_id=suppliers[part_supplier[key]].id,
                batch_code=batch, serial_number=f"{part.part_number}-{batch}-{idx:04d}", fitted_on=build_date,
            )
            db.add(comp)
            components[(reg, key)] = comp
    await db.flush()

    # ------------------------------------------------------------------ unsold stock at the showroom
    for idx, (vin, model, variant, colour, dealer) in enumerate(STOCK_SPECS, start=len(vehicle_specs) + 1):
        build_date = today - timedelta(days=21 + idx % 9)
        stock = Vehicle(vin=vin, registration_number=None, model=model, variant=variant, build_date=build_date,
                        sale_date=None, customer_name=None, last_recorded_odometer_km=0,
                        colour=colour, dealership_id=dealers[dealer].id)
        db.add(stock)
        await db.flush()
        for key, part in parts.items():
            batch = default_batches[key]
            db.add(VehicleComponent(
                vehicle_id=stock.id, part_id=part.id, supplier_id=suppliers[part_supplier[key]].id,
                batch_code=batch, serial_number=f"{part.part_number}-{batch}-{idx:04d}", fitted_on=build_date,
            ))
    await db.flush()

    # ------------------------------------------------------------------ historical claims (bonus insights + duplicate)
    def make_claim(number: str, reg: str, key: str, days_ago: int, odo: int, cause: str, category: CauseCategory, mechanic: str, language: str) -> WarrantyClaim:
        comp, part = components[(reg, key)], parts[key]
        labour = money(part.standard_labour_hours * LABOUR_RATE)
        filed = utcnow() - timedelta(days=days_ago)
        return WarrantyClaim(
            claim_number=number, mechanic_id=mechanics[mechanic].id, vehicle_id=vehicles[reg].id, component_id=comp.id,
            part_id=part.id, supplier_id=comp.supplier_id, batch_code=comp.batch_code, repair_date=today - timedelta(days=days_ago),
            odometer_km=odo, failure_description=cause, cause_category=category.value, repair_action="REPLACED",
            spoken_language=language, extraction_confidence=0.95, part_cost=part.unit_cost, labour_cost=labour,
            claim_amount=money(part.unit_cost + labour), status=ClaimStatus.FILED.value, exception_reasons=[],
            validation_snapshot={"seeded": True}, filed_at=filed, created_at=filed, updated_at=filed,
            stage="REIMBURSED", verdict="WARRANTY", dealer_decided_by="Arun Prakash", dealer_decided_at=filed,
            oem_decided_by="Kavitha Raman", oem_decided_at=filed, reimbursed_amount=money(part.unit_cost + labour), reimbursed_at=filed,
        )

    c1 = make_claim("W-2038", "TN10JK7788", "STARTER", 34, 21800, "Starter not cranking, worn brushes", CauseCategory.PREMATURE_WEAR, "M-101", "Tanglish")
    c2 = make_claim("W-2039", "TN07LM2244", "STARTER", 12, 25400, "Starter solenoid failure", CauseCategory.MANUFACTURING_DEFECT, "M-103", "English")
    c3 = make_claim("W-2040", "MH12CD5678", "CLUTCH", 20, 51000, "Clutch slipping, plate burnt", CauseCategory.PREMATURE_WEAR, "M-102", "Hinglish")
    # Submitted by the Chennai showroom and waiting for the manufacturer to verify (the manufacturer's voice demo).
    c0 = make_claim("W-2037", "TN45DZ9130", "WATERPUMP", 3, 47300, "Water pump leaking at the seal, coolant loss",
                    CauseCategory.MANUFACTURING_DEFECT, "M-101", "Tanglish")
    c0.stage, c0.oem_decided_by, c0.oem_decided_at, c0.reimbursed_amount, c0.reimbursed_at = "WITH_MANUFACTURER", None, None, None, None
    c0.dealer_note = "Customer complaint: coolant warning light. Mechanic found the pump seal leaking; covered under warranty."
    for c in (c0, c1, c2, c3):
        c.part_evidence = SEEDED_EVIDENCE[c.claim_number]
    db.add_all([c0, c1, c2, c3])
    await db.flush()

    def make_recovery(number: str, claim: WarrantyClaim, key: str, status: RecoveryStatus, reference: str | None) -> SupplierRecovery:
        part = parts[key]
        contract = contracts[(claim.supplier_id, part.category)]
        part_amt = money(claim.part_cost * contract.part_recovery_pct / 100)
        lab_amt = money(claim.labour_cost * contract.labour_recovery_pct / 100)
        return SupplierRecovery(
            recovery_number=number, claim_id=claim.id, supplier_id=claim.supplier_id, contract_id=contract.id,
            part_amount=part_amt, labour_amount=lab_amt, recoverable_amount=money(part_amt + lab_amt), status=status.value,
            submit_by=claim.repair_date + timedelta(days=contract.claim_window_days), supplier_reference=reference,
            decided_at=utcnow() if status != RecoveryStatus.PENDING_APPROVAL else None,
        )

    r1 = make_recovery("SR-1010", c1, "STARTER", RecoveryStatus.SUBMITTED_TO_SUPPLIER, "SRC-50000")
    r2 = make_recovery("SR-1011", c2, "STARTER", RecoveryStatus.PENDING_APPROVAL, None)
    r3 = make_recovery("SR-1012", c3, "CLUTCH", RecoveryStatus.SUBMITTED_TO_SUPPLIER, "SRC-49999")
    db.add_all([r1, r2, r3])
    await db.flush()
    db.add(ApprovalRequest(
        request_type=ApprovalType.SUPPLIER_RECOVERY_APPROVAL.value, status=ApprovalStatus.PENDING.value, claim_id=c2.id,
        recovery_id=r2.id, reasons=["SUPPLIER_RECOVERY_REQUIRES_APPROVAL"],
        summary=f"Recover {r2.recoverable_amount} from Meenakshi Auto Electricals for claim W-2039 (batch B-17)",
        amount=r2.recoverable_amount, priority=2,
    ))

    # ------------------------------------------------------------------ dealer-portal claims for the recovery agent
    from app.db.seed_dealer import seed_dealer_claims

    dealer_claims = await seed_dealer_claims(db)

    # ------------------------------------------------------------------ open job cards waiting for the mechanic
    db.add_all([
        JobCard(job_number="J-3001", vehicle_id=vehicles["KA05EF9012"].id, complaint="Battery warning light on, battery not charging",
                odometer_km=96500, status="OPEN", opened_by="Arun Prakash", dealership_id=dealers["DL-CHN"].id),
        JobCard(job_number="J-3002", vehicle_id=vehicles["MH12CD5678"].id, complaint="Clutch slipping again on slopes",
                odometer_km=51900, status="OPEN", opened_by="Arun Prakash", dealership_id=dealers["DL-CHN"].id),
    ])
    await db.flush()

    # Dealer-portal vehicles belong to the two-wheeler dealer; every claim belongs to the selling dealer
    # unless its job card says where it was repaired.
    await db.execute(update(Vehicle).where(Vehicle.dealership_id.is_(None)).values(dealership_id=dealers["DL-HYD"].id))
    vehicle_dealer = dict((await db.execute(select(Vehicle.id, Vehicle.dealership_id))).all())
    for claim in (await db.execute(select(WarrantyClaim).where(WarrantyClaim.dealership_id.is_(None)))).scalars():
        claim.dealership_id = vehicle_dealer.get(claim.vehicle_id)
        claim.verdict = claim.verdict or "WARRANTY"

    # ------------------------------------------------------------------ prototype logins
    by_code = {code: m for code, m in mechanics.items()}
    for username, password, role, name, title, mech, dealer in DEMO_USERS:
        db.add(User(username=username, password_hash=hash_password(password), role=role, display_name=name, title=title,
                    mechanic_id=by_code[mech].id if mech else None, dealership_id=dealers[dealer].id if dealer else None,
                    supplier_id=suppliers[SUPPLIER_USERS[username]].id if username in SUPPLIER_USERS else None))
    for username, name, code in SUPPLIER_LOGINS:
        db.add(User(username=username, password_hash=hash_password("supplier@123"), role="supplier", display_name=name,
                    title=f"Quality Head, {suppliers[code].name}", supplier_id=suppliers[code].id))

    # ------------------------------------------------------------------ sequences
    db.add_all([
        DocumentSequence(name=JOB_CARD_SEQUENCE, prefix="J", next_value=3003),
        DocumentSequence(name=CLAIM_SEQUENCE, prefix="W", next_value=2041),
        DocumentSequence(name=RECOVERY_SEQUENCE, prefix="SR", next_value=1013),
        DocumentSequence(name=RECOVERY_REFERENCE_SEQUENCE, prefix="SRC", next_value=50001),
    ])
    await db.commit()
    return {
        "suppliers": len(suppliers),
        "parts": len(parts),
        "vehicles": len(vehicles),
        "mechanics": len(mechanics),
        "dealerships": len(dealers),
        "stock_vehicles": len(STOCK_SPECS),
        "users": len(DEMO_USERS),
        "historical_claims": 4,
        "dealer_claims": dealer_claims,
    }
