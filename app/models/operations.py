"""Operational data: voice sessions, the agent audit trail, and document number sequences."""

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import JSON, DateTime, ForeignKey, Integer, Numeric, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, utcnow


class VoiceSession(TimestampMixin, Base):
    __tablename__ = "voice_sessions"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    mechanic_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("mechanics.id"), index=True)
    role: Mapped[str] = mapped_column(String(16), default="mechanic")  # which agent ran: showroom | mechanic
    channel: Mapped[str] = mapped_column(String(16), default="voice")  # voice | text | api
    status: Mapped[str] = mapped_column(String(16), index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    claim_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    draft_snapshot: Mapped[dict] = mapped_column(JSON, default=dict)
    turn_count: Mapped[int] = mapped_column(Integer, default=0)
    total_turn_latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    estimated_cost_inr: Mapped[Decimal] = mapped_column(Numeric(12, 4), default=Decimal("0"))


class AgentEvent(Base):
    """Append-only audit trail of every agent action, human step and latency sample."""

    __tablename__ = "agent_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    event_type: Mapped[str] = mapped_column(String(48), index=True)
    actor: Mapped[str] = mapped_column(String(16))
    voice_session_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, index=True)
    claim_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, index=True)
    tool_name: Mapped[str | None] = mapped_column(String(64))
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    message: Mapped[str] = mapped_column(String(500), default="")
    payload: Mapped[dict] = mapped_column(JSON, default=dict)


class DocumentSequence(Base):
    __tablename__ = "document_sequences"

    name: Mapped[str] = mapped_column(String(32), primary_key=True)
    prefix: Mapped[str] = mapped_column(String(8))
    next_value: Mapped[int] = mapped_column(Integer)
