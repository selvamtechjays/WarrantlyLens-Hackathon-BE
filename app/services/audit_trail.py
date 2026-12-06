"""Audit trail: persists every agent action / human step and fans it out to live dashboards."""

import json
import logging
import uuid
from typing import Any

from app.core.event_bus import DASHBOARD_TOPIC, event_bus
from app.db.session import session_factory
from app.models import AgentEvent
from app.models.enums import EventActor, EventType

logger = logging.getLogger(__name__)


def _jsonable(value: Any) -> Any:
    return json.loads(json.dumps(value, default=str))


def serialize_event(event: AgentEvent) -> dict:
    return {
        "id": event.id,
        "occurred_at": event.occurred_at.isoformat() if event.occurred_at else None,
        "event_type": event.event_type,
        "actor": event.actor,
        "voice_session_id": str(event.voice_session_id) if event.voice_session_id else None,
        "claim_id": str(event.claim_id) if event.claim_id else None,
        "tool_name": event.tool_name,
        "latency_ms": event.latency_ms,
        "message": event.message,
        "payload": event.payload,
    }


async def record_event(
    event_type: EventType,
    actor: EventActor,
    message: str = "",
    *,
    voice_session_id: uuid.UUID | None = None,
    claim_id: uuid.UUID | None = None,
    tool_name: str | None = None,
    latency_ms: int | None = None,
    payload: dict | None = None,
) -> dict:
    """Write one audit event in its own transaction (never coupled to business transactions)."""
    event = AgentEvent(
        event_type=event_type.value,
        actor=actor.value,
        message=message[:500],
        voice_session_id=voice_session_id,
        claim_id=claim_id,
        tool_name=tool_name,
        latency_ms=latency_ms,
        payload=_jsonable(payload or {}),
    )
    try:
        async with session_factory()() as db:
            db.add(event)
            await db.commit()
            await db.refresh(event)
    except Exception:  # audit must never break the conversation
        logger.exception("Failed to persist audit event %s", event_type)
    data = serialize_event(event)
    event_bus.publish(DASHBOARD_TOPIC, {"type": "agent_event", "event": data})
    return data
