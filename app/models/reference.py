"""Reference / master data: suppliers, parts, contracts, vehicles, build records, warranties, mechanics."""

import uuid
from datetime import date
from decimal import Decimal

from sqlalchemy import JSON, Boolean, Date, ForeignKey, Integer, Numeric, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin


class Supplier(TimestampMixin, Base):
    __tablename__ = "suppliers"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    code: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(200))
    country: Mapped[str] = mapped_column(String(64), default="India")
    preferred_language: Mapped[str] = mapped_column(String(32), default="English")
    contact_email: Mapped[str | None] = mapped_column(String(200))

    contracts: Mapped[list["SupplierContract"]] = relationship(back_populates="supplier")


class Part(TimestampMixin, Base):
    __tablename__ = "parts"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    part_number: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(200))
    category: Mapped[str] = mapped_column(String(64), index=True)
    # Spoken aliases in English / Tamil / Hindi transliteration used for deterministic matching.
    aliases: Mapped[list[str]] = mapped_column(JSON, default=list)
    unit_cost: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    standard_labour_hours: Mapped[Decimal] = mapped_column(Numeric(6, 2), default=Decimal("1.0"))
    # Made in our own plant: there is no supplier to recover from.
    in_house: Mapped[bool] = mapped_column(Boolean, default=False)


class SupplierContract(TimestampMixin, Base):
    __tablename__ = "supplier_contracts"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    contract_number: Mapped[str] = mapped_column(String(64), unique=True)
    supplier_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("suppliers.id"), index=True)
    part_category: Mapped[str] = mapped_column(String(64), index=True)
    coverage_months: Mapped[int] = mapped_column(Integer)  # from part fitment date
    coverage_km: Mapped[int] = mapped_column(Integer)
    part_recovery_pct: Mapped[Decimal] = mapped_column(Numeric(5, 2))  # 0-100
    labour_recovery_pct: Mapped[Decimal] = mapped_column(Numeric(5, 2))  # 0-100
    labour_cap: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))  # max labour reimbursed per claim
    claim_window_days: Mapped[int] = mapped_column(Integer)  # recovery must be raised within N days of repair
    excluded_causes: Mapped[list[str]] = mapped_column(JSON, default=list)
    # What the mechanic must report for this part before it can be claimed: [{"key", "label", "question"}].
    evidence_required: Mapped[list[dict]] = mapped_column(JSON, default=list)
    valid_from: Mapped[date] = mapped_column(Date)
    valid_to: Mapped[date] = mapped_column(Date)

    supplier: Mapped[Supplier] = relationship(back_populates="contracts")


class Dealership(TimestampMixin, Base):
    """A showroom + workshop that sells vehicles and files warranty claims with the manufacturer."""

    __tablename__ = "dealerships"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    code: Mapped[str] = mapped_column(String(16), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(200))
    city: Mapped[str] = mapped_column(String(100))
    contact_name: Mapped[str] = mapped_column(String(200), default="")
    phone: Mapped[str] = mapped_column(String(20), default="")


class Vehicle(TimestampMixin, Base):
    __tablename__ = "vehicles"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    vin: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    # Registration, sale and customer are empty while the vehicle is unsold dealer stock.
    registration_number: Mapped[str | None] = mapped_column(String(32), unique=True, index=True)
    model: Mapped[str] = mapped_column(String(100))
    variant: Mapped[str | None] = mapped_column(String(100))
    build_date: Mapped[date] = mapped_column(Date)
    sale_date: Mapped[date | None] = mapped_column(Date)
    customer_name: Mapped[str | None] = mapped_column(String(200))
    customer_phone: Mapped[str | None] = mapped_column(String(20))
    last_recorded_odometer_km: Mapped[int] = mapped_column(Integer, default=0)
    # Dealership holding the vehicle in stock, then the one that sold it.
    dealership_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("dealerships.id"), index=True)
    colour: Mapped[str | None] = mapped_column(String(40))

    components: Mapped[list["VehicleComponent"]] = relationship(back_populates="vehicle")
    dealership: Mapped["Dealership | None"] = relationship()
    warranty_policies: Mapped[list["WarrantyPolicy"]] = relationship(back_populates="vehicle")


class VehicleComponent(TimestampMixin, Base):
    """Build record line: which part, from which supplier and batch, went into which vehicle."""

    __tablename__ = "vehicle_components"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    vehicle_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("vehicles.id"), index=True)
    part_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("parts.id"), index=True)
    supplier_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("suppliers.id"), index=True)
    batch_code: Mapped[str] = mapped_column(String(64), index=True)
    serial_number: Mapped[str] = mapped_column(String(64), unique=True)
    fitted_on: Mapped[date] = mapped_column(Date)

    vehicle: Mapped[Vehicle] = relationship(back_populates="components")
    part: Mapped[Part] = relationship()
    supplier: Mapped[Supplier] = relationship()


class WarrantyPolicy(TimestampMixin, Base):
    __tablename__ = "warranty_policies"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    vehicle_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("vehicles.id"), index=True)
    plan_name: Mapped[str] = mapped_column(String(100))
    start_date: Mapped[date] = mapped_column(Date)
    duration_months: Mapped[int] = mapped_column(Integer)
    km_limit: Mapped[int] = mapped_column(Integer)
    excluded_part_categories: Mapped[list[str]] = mapped_column(JSON, default=list)

    vehicle: Mapped[Vehicle] = relationship(back_populates="warranty_policies")


class Mechanic(TimestampMixin, Base):
    __tablename__ = "mechanics"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    employee_code: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    full_name: Mapped[str] = mapped_column(String(200))
    workshop: Mapped[str] = mapped_column(String(200))
    preferred_language: Mapped[str] = mapped_column(String(32), default="English")
