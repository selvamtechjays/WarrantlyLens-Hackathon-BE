"""Prototype login: one user per role."""

import uuid

from sqlalchemy import ForeignKey, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin
from app.models.reference import Dealership, Mechanic, Supplier


class User(TimestampMixin, Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(200))
    role: Mapped[str] = mapped_column(String(16), index=True)  # showroom | mechanic | manufacturer | supplier
    display_name: Mapped[str] = mapped_column(String(200))
    title: Mapped[str] = mapped_column(String(100), default="")
    mechanic_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("mechanics.id"))
    dealership_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("dealerships.id"))
    supplier_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("suppliers.id"))

    mechanic: Mapped[Mechanic | None] = relationship()
    dealership: Mapped["Dealership | None"] = relationship()
    supplier: Mapped["Supplier | None"] = relationship()
