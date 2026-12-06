"""Real-time voice channel: WebSocket bridged to the Gemini Live API. The agent depends on the signed-in role."""

import asyncio
import logging

from fastapi import APIRouter, Query, WebSocket, WebSocketDisconnect

from app.agent.live_gateway import GeminiLiveVoiceGateway
from app.agent.session_registry import MechanicNotFound, intake_sessions
from app.core.auth import read_token
from app.core.config import get_settings
from app.models.enums import EventActor, EventType, VoiceSessionStatus
from app.services.audit_trail import record_event

router = APIRouter(tags=["voice"])
logger = logging.getLogger(__name__)


@router.websocket("/voice/sessions")
async def voice_session(
    websocket: WebSocket,
    token: str | None = Query(None, description="Login token (browsers cannot set WebSocket headers)"),
    kind: str | None = Query(None, description="showroom | mechanic | manufacturer; defaults to the user's role"),
    job: str | None = Query(None, description="Mechanic only: job card number to diagnose, e.g. J-3001"),
    mechanic: str | None = Query(None, description="Mechanic employee code; defaults to the signed-in mechanic"),
):
    await websocket.accept()
    settings = get_settings()
    user = read_token(token)
    if user is None:
        await websocket.send_json({"type": "error", "message": "Sign in required"})
        await websocket.close(code=4401)
        return
    kind = kind or user.role
    if kind not in user.roles or kind not in ("showroom", "mechanic", "manufacturer"):
        await websocket.send_json({"type": "error", "message": f"Your role cannot open a {kind} voice session"})
        await websocket.close(code=4403)
        return
    try:
        if kind == "showroom":
            intake = await intake_sessions.open_showroom(user.name, channel="voice", dealership_code=user.dealership)
        elif kind == "manufacturer":
            intake = await intake_sessions.open_manufacturer(user.name, user.title, channel="voice")
        else:
            intake = await intake_sessions.open(mechanic or user.mechanic_code or "M-101", channel="voice", job_number=job)
    except MechanicNotFound as exc:
        await websocket.send_json({"type": "error", "message": str(exc)})
        await websocket.close(code=4404)
        return

    status = VoiceSessionStatus.COMPLETED
    try:
        await asyncio.wait_for(GeminiLiveVoiceGateway(websocket, intake, settings).run(), settings.voice_session_max_seconds)
    except WebSocketDisconnect:
        pass
    except TimeoutError:
        try:
            await websocket.send_json({"type": "notification", "message": f"Session limit of {settings.voice_session_max_seconds // 60} minutes reached"})
        except Exception:
            pass
    except Exception as exc:
        status = VoiceSessionStatus.FAILED
        logger.exception("Voice session %s failed", intake.session_id)
        await record_event(
            EventType.ERROR, EventActor.SYSTEM, f"Voice session failed: {exc.__class__.__name__}: {exc}"[:500],
            voice_session_id=intake.session_id,
        )
        try:
            await websocket.send_json({"type": "error", "message": f"Voice session failed: {exc}"})
        except Exception:
            pass
    finally:
        await intake_sessions.close(intake.session_id, status)
        try:
            await websocket.send_json({"type": "session_ended", "session_id": str(intake.session_id)})
            await websocket.close()
        except Exception:
            pass
