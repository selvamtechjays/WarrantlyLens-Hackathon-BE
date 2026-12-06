"""Agent tool console: drive the exact same tool layer over REST.

Used for automated tests, scripted demos (Demo Replay) and as a fallback when voice is unavailable.
Every call goes through the same ToolExecutor, rules, confirmation gate and audit trail as voice.
"""

import uuid
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException

from app.agent.session_registry import MechanicNotFound, intake_sessions
from app.agent.tools import MANUFACTURER_TOOL_SPECS, SHOWROOM_TOOL_SPECS, TOOL_SPECS, function_declarations
from app.api.deps import current_user
from app.core.auth import Principal
from app.models.enums import EventActor, EventType, VoiceSessionStatus
from app.schemas import AgentSessionCreateIn, AgentSessionOut, ToolInvocationOut
from app.services.audit_trail import record_event

router = APIRouter(prefix="/agent", tags=["agent"])


@router.get("/tools", summary="Function declarations exposed to Gemini, per agent")
async def list_tools() -> dict:
    return {"mechanic": function_declarations(TOOL_SPECS), "showroom": function_declarations(SHOWROOM_TOOL_SPECS),
            "manufacturer": function_declarations(MANUFACTURER_TOOL_SPECS)}


def _out(s) -> AgentSessionOut:
    return AgentSessionOut(session_id=s.session_id, mechanic_name=s.display_name, channel=s.channel, role=s.role,
                           job_card=s.job_card, draft=s.workflow.draft.to_public_dict())


@router.post("/sessions", response_model=AgentSessionOut, status_code=201)
async def open_session(body: AgentSessionCreateIn, user: Principal = Depends(current_user)) -> AgentSessionOut:
    kind = body.kind or ("mechanic" if body.mechanic_code else user.role)
    if kind not in user.roles or kind not in ("showroom", "mechanic", "manufacturer"):
        raise HTTPException(403, f"Your role cannot open a {kind} agent session")
    try:
        if kind == "showroom":
            session = await intake_sessions.open_showroom(user.name, channel="api", dealership_code=user.dealership)
        elif kind == "manufacturer":
            session = await intake_sessions.open_manufacturer(user.name, user.title, channel="api")
        else:
            session = await intake_sessions.open(body.mechanic_code or user.mechanic_code or "M-101", channel="api",
                                                 job_number=body.job_number)
    except MechanicNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    return _out(session)


def _session(session_id: uuid.UUID):
    session = intake_sessions.get(session_id)
    if session is None:
        raise HTTPException(404, "Session not found or already closed")
    return session


@router.get("/sessions/{session_id}", response_model=AgentSessionOut)
async def get_session(session_id: uuid.UUID) -> AgentSessionOut:
    return _out(_session(session_id))


@router.post("/sessions/{session_id}/utterances", summary="Record a speaker utterance (counts as a turn)")
async def mechanic_utterance(session_id: uuid.UUID, text: str = Body(..., embed=True)) -> dict:
    s = _session(session_id)
    s.workflow.register_mechanic_turn()
    actor = EventActor.SHOWROOM if s.role == "showroom" else EventActor.MECHANIC
    await record_event(EventType.MECHANIC_UTTERANCE, actor, text, voice_session_id=session_id)
    return {"mechanic_turns": s.workflow.draft.mechanic_turns}


@router.post("/sessions/{session_id}/confirm", summary="Speaker taps Confirm on the open read-back")
async def confirm(session_id: uuid.UUID) -> dict:
    return await _session(session_id).workflow.register_ui_confirmation()


@router.post("/sessions/{session_id}/submit", response_model=ToolInvocationOut,
             summary="The user pressed Submit under the analysis: saves exactly what was read back, nothing else")
async def submit_on_screen(session_id: uuid.UUID, user: Principal = Depends(current_user)) -> ToolInvocationOut:
    s = _session(session_id)
    step = s.workflow.submit_on_screen()
    if step is None:
        raise HTTPException(409, "Nothing is ready to submit. The agent prepares it and reads it back first.")
    name, args = step
    actor = {"showroom": EventActor.SHOWROOM, "manufacturer": EventActor.MANUFACTURER}.get(s.role, EventActor.MECHANIC)
    await record_event(EventType.MECHANIC_CONFIRMED, actor, f"{user.name} pressed Submit on screen", voice_session_id=session_id)
    result = await s.executor.execute(name, args)
    return ToolInvocationOut(tool=name, result=result, draft=s.workflow.draft.to_public_dict())


@router.post("/sessions/{session_id}/tools/{tool_name}", response_model=ToolInvocationOut)
async def invoke_tool(session_id: uuid.UUID, tool_name: str, args: dict[str, Any] = Body(default_factory=dict)) -> ToolInvocationOut:
    s = _session(session_id)
    if tool_name not in s.tool_names:
        raise HTTPException(404, f"Unknown tool '{tool_name}' for the {s.role} agent")
    result = await s.executor.execute(tool_name, args)
    return ToolInvocationOut(tool=tool_name, result=result, draft=s.workflow.draft.to_public_dict())


@router.delete("/sessions/{session_id}", status_code=204)
async def close_session(session_id: uuid.UUID) -> None:
    _session(session_id)
    await intake_sessions.close(session_id, VoiceSessionStatus.COMPLETED)
