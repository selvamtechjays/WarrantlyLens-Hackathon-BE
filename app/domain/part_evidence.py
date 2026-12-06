"""What each supplier needs from the mechanic before a failed part can be claimed (and later recovered).

Every supplier contract lists the evidence for its part category (seeded from REQUIREMENTS below). The mechanic agent
asks for each item; the report cannot be read back or submitted until all of them are answered. The answers travel
with the claim to the showroom, the manufacturer and the supplier.
"""

from __future__ import annotations

# category -> [(key, label, question)]
REQUIREMENTS: dict[str, list[tuple[str, str, str]]] = {
    "STARTER_MOTOR": [
        ("symptom", "Symptom", "What did the customer notice: no crank, clicking, or grinding?"),
        ("failure_mode", "Failed inside", "What failed inside: brushes, solenoid, armature or drive gear?"),
        ("battery_voltage", "Battery voltage", "What was the battery voltage, to rule out the battery?"),
        ("seal_intact", "Seal intact", "Was the starter seal intact, never opened before?"),
    ],
    "ELECTRICAL_CHARGING": [
        ("symptom", "Symptom", "What did the customer notice: battery light, flat battery, noise?"),
        ("charging_voltage", "Charging voltage", "What was the charging voltage at idle?"),
        ("failure_mode", "Failed inside", "What failed: diode, regulator, bearing or brushes?"),
        ("water_ingress", "Water or oil entry", "Any water entry or oil leak onto the alternator?"),
    ],
    "CLUTCH": [
        ("symptom", "Symptom", "What was the symptom: slipping, judder or hard pedal?"),
        ("lining_mm", "Lining left", "How much friction lining is left, in mm?"),
        ("oil_contamination", "Oil on plate", "Any oil on the plate from a seal leak?"),
        ("usage", "Usage", "Any towing, overloading or riding the clutch?"),
    ],
    "BRAKES": [
        ("symptom", "Symptom", "What was the symptom: noise, vibration, long stopping?"),
        ("pad_mm", "Pad left", "How much pad is left, in mm?"),
        ("rotor_condition", "Disc condition", "What is the disc condition: scored, warped or fine?"),
        ("usage", "Usage", "Any heavy load or hill driving?"),
    ],
    "FUEL_SYSTEM": [
        ("symptom", "Symptom", "What was the symptom: no start, stalling, low power?"),
        ("fuel_pressure", "Fuel pressure", "What was the fuel pressure reading?"),
        ("fuel_quality", "Fuel quality", "Any fuel contamination or adulteration seen?"),
        ("failure_mode", "Failed inside", "What failed: pump motor, filter sock, sender or connector?"),
    ],
    "ELECTRONICS": [
        ("fault_codes", "Fault codes", "Which fault codes were stored?"),
        ("water_ingress", "Water entry", "Any water entry or corrosion?"),
        ("connector_condition", "Connector", "Were the connectors and wiring intact?"),
        ("failure_mode", "Failure", "What exactly failed in the unit?"),
    ],
    "COOLING": [
        ("leak_location", "Leak at", "Where was the leak: seal, body or bearing?"),
        ("coolant", "Coolant", "Was the correct coolant used, at the right level?"),
        ("overheating", "Overheated", "Did the engine overheat?"),
        ("symptom", "Symptom", "What did the customer notice: coolant loss, warning light, noise?"),
    ],
}


def for_category(category: str | None) -> list[dict]:
    return [{"key": k, "label": label, "question": q} for k, label, q in REQUIREMENTS.get(category or "", [])]


def normalise_key(raw: str, required: list[dict]) -> str | None:
    """Map what the model sent ('Battery voltage', 'battery_voltage') onto a required key."""
    key = (raw or "").strip().lower().replace(" ", "_").replace("-", "_")
    for item in required:
        if key in (item["key"], item["label"].lower().replace(" ", "_")):
            return item["key"]
    return key or None if not required else None


def missing(required: list[dict], answers: dict) -> list[dict]:
    return [item for item in required if not str(answers.get(item["key"]) or "").strip()]


def labelled(required: list[dict], answers: dict) -> list[dict]:
    """Answers with their labels, in the contract's order (for read-backs and screens)."""
    out = [{"key": i["key"], "label": i["label"], "value": answers.get(i["key"])} for i in required]
    known = {i["key"] for i in required}
    out += [{"key": k, "label": k.replace("_", " ").capitalize(), "value": v} for k, v in answers.items() if k not in known]
    return out


# Typical answers for a genuine part failure, per check. Used by the deterministic eval agent and the tests.
SAMPLE_ANSWERS = {
    "symptom": "as the customer reported", "failure_mode": "internal wear", "battery_voltage": "12.5 V", "seal_intact": "yes",
    "charging_voltage": "12.1 V", "water_ingress": "no", "lining_mm": "1.0", "oil_contamination": "no", "usage": "normal city use",
    "pad_mm": "2.0", "rotor_condition": "fine", "fuel_pressure": "3.5 bar", "fuel_quality": "clean",
    "fault_codes": "P0601", "connector_condition": "intact", "leak_location": "shaft seal", "coolant": "correct, level low",
    "overheating": "no",
}


def sample_answers(required: list[dict]) -> list[dict]:
    return [{"item": i["key"], "value": SAMPLE_ANSWERS.get(i["key"], "checked, normal")} for i in required]


def sample_for(category: str) -> list[dict]:
    return sample_answers(for_category(category))


def sample_sentence(required: list[dict]) -> str:
    return ", ".join(f"{i['label']}: {SAMPLE_ANSWERS.get(i['key'], 'checked, normal')}" for i in required) + "."
