"""Showroom records: a sale (purchase history + warranty start) and a claim ticket (job card).

The single place these rows are written, used by both the showroom voice agent (after its read-back) and the
showroom screens (forms), so the checks are the same whichever way the advisor records it.
"""

from __future__ import annotations

import uuid
from datetime import date

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import JobCard, Vehicle, WarrantyPolicy
from app.models.enums import EventActor, EventType, JobCardStatus
from app.services.audit_trail import record_event
from app.services.sequences import JOB_CARD_SEQUENCE, next_document_number

STANDARD_PLAN = ("Standard 3 years / 100,000 km", 36, 100000, ["BRAKES"])


class RecordError(Exception):
    def __init__(self, message: str, status_code: int = 409) -> None:
        super().__init__(message)
        self.status_code = status_code


async def registration_taken(db: AsyncSession, registration: str, except_id: uuid.UUID | None = None) -> bool:
    stmt = select(func.count()).select_from(Vehicle).where(Vehicle.registration_number == registration)
    if except_id:
        stmt = stmt.where(Vehicle.id != except_id)
    return bool((await db.execute(stmt)).scalar_one())


async def record_sale(db: AsyncSession, vehicle_id: uuid.UUID, *, customer_name: str, customer_phone: str | None,
                      registration_number: str | None, sale_date: date, dealership_id: uuid.UUID | None, by: str,
                      voice_session_id: uuid.UUID | None = None) -> dict:
    vehicle = await db.get(Vehicle, vehicle_id, with_for_update=True)
    if vehicle is None:
        raise RecordError("Vehicle not found", 404)
    if vehicle.sale_date is not None:
        raise RecordError(f"{vehicle.vin} was already sold on {vehicle.sale_date.isoformat()} to {vehicle.customer_name}")
    if not (customer_name or "").strip():
        raise RecordError("Customer name is required", 422)
    if registration_number and await registration_taken(db, registration_number):
        raise RecordError(f"Registration {registration_number} is already used by another vehicle")
    vehicle.sale_date = sale_date
    vehicle.customer_name = customer_name.strip()
    vehicle.customer_phone = customer_phone or None
    vehicle.registration_number = registration_number or None
    vehicle.dealership_id = dealership_id or vehicle.dealership_id
    plan, months, km_limit, excluded = STANDARD_PLAN
    db.add(WarrantyPolicy(vehicle_id=vehicle.id, plan_name=plan, start_date=sale_date, duration_months=months,
                          km_limit=km_limit, excluded_part_categories=excluded))
    await db.commit()
    ident = vehicle.registration_number or vehicle.vin
    result = {"kind": "SALE", "vin": vehicle.vin, "registration_number": vehicle.registration_number,
              "customer_name": vehicle.customer_name, "model": vehicle.model, "variant": vehicle.variant,
              "sale_date": sale_date.isoformat(), "warranty_plan": plan}
    await record_event(EventType.SALE_RECORDED, EventActor.SHOWROOM, f"Sale recorded by {by}: {ident} to {vehicle.customer_name}",
                       voice_session_id=voice_session_id, payload=result)
    return result


async def open_job_card(db: AsyncSession, vehicle_id: uuid.UUID, *, complaint: str, odometer_km: int | None,
                        customer_phone: str | None, opened_by: str, dealership_id: uuid.UUID | None,
                        voice_session_id: uuid.UUID | None = None) -> dict:
    vehicle = await db.get(Vehicle, vehicle_id)
    if vehicle is None:
        raise RecordError("Vehicle not found", 404)
    if vehicle.sale_date is None:
        raise RecordError("This vehicle is unsold stock, so there is no customer warranty yet. Record the sale first.", 422)
    if not (complaint or "").strip():
        raise RecordError("Describe the customer's problem", 422)
    if odometer_km is not None and odometer_km < vehicle.last_recorded_odometer_km:
        raise RecordError(f"Odometer {odometer_km:,} km is below the last recorded {vehicle.last_recorded_odometer_km:,} km", 422)
    existing = (await db.execute(select(JobCard).where(
        JobCard.vehicle_id == vehicle.id, JobCard.status == JobCardStatus.OPEN.value))).scalars().first()
    if existing is not None:
        raise RecordError(f"Claim ticket {existing.job_number} is already open for this vehicle ({existing.complaint})")
    number = await next_document_number(db, JOB_CARD_SEQUENCE)
    db.add(JobCard(job_number=number, vehicle_id=vehicle.id, complaint=complaint.strip(), odometer_km=odometer_km,
                   status=JobCardStatus.OPEN.value, opened_by=opened_by, voice_session_id=voice_session_id,
                   dealership_id=dealership_id))
    if customer_phone:
        vehicle.customer_phone = customer_phone
    await db.commit()
    ident = vehicle.registration_number or vehicle.vin
    result = {"kind": "JOB_CARD", "job_number": number, "registration_number": ident, "model": vehicle.model,
              "customer_name": vehicle.customer_name, "complaint": complaint.strip(), "odometer_km": odometer_km}
    await record_event(EventType.JOB_CARD_OPENED, EventActor.SHOWROOM, f"Claim ticket {number} opened by {opened_by} for {ident}: {complaint.strip()}",
                       voice_session_id=voice_session_id, payload=result)
    return result
