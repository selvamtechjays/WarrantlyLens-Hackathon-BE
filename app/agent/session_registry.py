"""Creates agent sessions (mechanic, showroom or manufacturer) and keeps the live ones addressable by id."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.agent.intake_workflow import WarrantyClaimIntakeWorkflow
from app.agent.manufacturer_workflow import ManufacturerWorkflow
from app.agent.prompts import build_instruction, build_manufacturer_instruction, build_showroom_instruction
from app.agent.showroom_workflow import ShowroomWorkflow
from app.agent.tools import (
    MANUFACTURER_TOOL_NAMES,
    MANUFACTURER_TOOL_SPECS,
    SHOWROOM_TOOL_NAMES,
    SHOWROOM_TOOL_SPECS,
    TOOL_NAMES,
    TOOL_SPECS,
    ToolExecutor,
    function_declarations,
)
from app.db.session import session_factory
from app.models import Dealership, JobCard, Mechanic, VoiceSession
from app.models.enums import EventActor, EventType, JobCardStatus, VoiceSessionStatus
from app.services.audit_trail import record_event


class MechanicNotFound(LookupError):
    pass


@dataclass
class IntakeSession:
    session_id: uuid.UUID
    workflow: WarrantyClaimIntakeWorkflow | ShowroomWorkflow | ManufacturerWorkflow
    executor: ToolExecutor
    channel: str
    role: str  # mechanic | showroom | manufacturer
    display_name: str
    instruction: str
    declarations: list[dict] = field(default_factory=list)
    mechanic: Mechanic | None = None
    job_card: dict | None = None

    @property
    def tool_names(self) -> frozenset[str]:
        return self.executor.tool_names


class IntakeSessionRegistry:
    def __init__(self) -> None:
        self._sessions: dict[uuid.UUID, IntakeSession] = {}

    async def open(self, mechanic_ref: str, channel: str, job_number: str | None = None) -> IntakeSession:
        """Mechanic agent: diagnose a job card (or a walk-in) into a warranty claim."""
        async with session_factory()() as db:
            mechanic = await self._find_mechanic(db, mechanic_ref)
            job = None
            if job_number:
                job = (await db.execute(
                    select(JobCard).options(selectinload(JobCard.vehicle)).where(JobCard.job_number == job_number.upper())
                )).scalar_one_or_none()
                if job is None:
                    raise MechanicNotFound(f"Job card '{job_number}' not found")
                if job.status != JobCardStatus.OPEN.value:
                    raise MechanicNotFound(f"Job card {job.job_number} is already {job.status.lower()}")
            voice_session = VoiceSession(mechanic_id=mechanic.id, role="mechanic", channel=channel, status=VoiceSessionStatus.ACTIVE.value)
            db.add(voice_session)
            await db.commit()
            await db.refresh(voice_session)
        job_card = None
        if job is not None:
            job_card = {"job_number": job.job_number, "job_card_id": str(job.id), "registration_number": job.vehicle.registration_number,
                        "model": job.vehicle.model, "complaint": job.complaint, "odometer_km": job.odometer_km,
                        "dealership_id": str(job.dealership_id) if job.dealership_id else None}
        workflow = WarrantyClaimIntakeWorkflow(voice_session_id=voice_session.id, mechanic_id=mechanic.id)
        # The scripted REST channel (Demo Replay, tests) uses the free deterministic recovery planner downstream.
        workflow.recovery_planner = None if channel == "voice" else "rules"
        instruction = build_instruction(mechanic_name=mechanic.full_name, preferred_language=mechanic.preferred_language,
                                        repair_date=date.today().isoformat(), job_card=job_card)
        session = IntakeSession(voice_session.id, workflow, ToolExecutor(workflow, TOOL_NAMES), channel, "mechanic",
                                mechanic.full_name, instruction, function_declarations(TOOL_SPECS), mechanic, job_card)
        self._sessions[voice_session.id] = session
        await record_event(
            EventType.SESSION_STARTED, EventActor.MECHANIC,
            f"{mechanic.full_name} started a {channel} session" + (f" on job card {job_card['job_number']}" if job_card else ""),
            voice_session_id=voice_session.id,
            payload={"mechanic": mechanic.employee_code, "channel": channel, "job_card": job_card and job_card["job_number"]},
        )
        if job_card:
            await workflow.attach_job_card(job_card)
        return session

    async def open_showroom(self, advisor_name: str, channel: str, dealership_code: str | None = None) -> IntakeSession:
        """Showroom agent: bookings, claim tickets, and the showroom's decision on each ticket."""
        async with session_factory()() as db:
            dealer = (await db.execute(select(Dealership).where(Dealership.code == dealership_code))).scalar_one_or_none() \
                if dealership_code else None
            voice_session = VoiceSession(mechanic_id=None, role="showroom", channel=channel, status=VoiceSessionStatus.ACTIVE.value)
            db.add(voice_session)
            await db.commit()
            await db.refresh(voice_session)
        workflow = ShowroomWorkflow(voice_session_id=voice_session.id, advisor_name=advisor_name,
                                    dealership_id=dealer.id if dealer else None)
        instruction = build_showroom_instruction(advisor_name=advisor_name, today=date.today().isoformat(),
                                                 dealership=f"{dealer.name}, {dealer.city}" if dealer else "the showroom")
        session = IntakeSession(voice_session.id, workflow, ToolExecutor(workflow, SHOWROOM_TOOL_NAMES), channel, "showroom",
                                advisor_name, instruction, function_declarations(SHOWROOM_TOOL_SPECS))
        self._sessions[voice_session.id] = session
        await record_event(
            EventType.SESSION_STARTED, EventActor.SHOWROOM, f"{advisor_name} started a showroom {channel} session",
            voice_session_id=voice_session.id, payload={"role": "showroom", "channel": channel},
        )
        return session

    async def open_manufacturer(self, user_name: str, title: str, channel: str) -> IntakeSession:
        """Manufacturer agent: verifies and reimburses dealer claims, then supplier recovery, step by step by voice."""
        async with session_factory()() as db:
            voice_session = VoiceSession(mechanic_id=None, role="manufacturer", channel=channel, status=VoiceSessionStatus.ACTIVE.value)
            db.add(voice_session)
            await db.commit()
            await db.refresh(voice_session)
        workflow = ManufacturerWorkflow(voice_session_id=voice_session.id, user_name=user_name,
                                        recovery_planner=None if channel == "voice" else "rules")
        instruction = build_manufacturer_instruction(user_name=user_name, title=title, today=date.today().isoformat())
        session = IntakeSession(voice_session.id, workflow, ToolExecutor(workflow, MANUFACTURER_TOOL_NAMES), channel, "manufacturer",
                                user_name, instruction, function_declarations(MANUFACTURER_TOOL_SPECS))
        self._sessions[voice_session.id] = session
        await record_event(
            EventType.SESSION_STARTED, EventActor.MANUFACTURER, f"{user_name} started a manufacturer {channel} session",
            voice_session_id=voice_session.id, payload={"role": "manufacturer", "channel": channel},
        )
        return session

    @staticmethod
    async def _find_mechanic(db, mechanic_ref: str) -> Mechanic:
        stmt = select(Mechanic).where(Mechanic.employee_code == mechanic_ref.upper())
        mechanic = (await db.execute(stmt)).scalar_one_or_none()
        if mechanic is None:
            try:
                mechanic = await db.get(Mechanic, uuid.UUID(mechanic_ref))
            except ValueError:
                mechanic = None
        if mechanic is None:
            raise MechanicNotFound(f"Mechanic '{mechanic_ref}' not found")
        return mechanic

    def get(self, session_id: uuid.UUID) -> IntakeSession | None:
        return self._sessions.get(session_id)

    async def close(self, session_id: uuid.UUID, status: VoiceSessionStatus) -> None:
        session = self._sessions.pop(session_id, None)
        if session is None:
            return
        if status == VoiceSessionStatus.COMPLETED and not session.workflow.has_output():
            status = VoiceSessionStatus.ABANDONED
        await session.workflow.close(status)
        await record_event(EventType.SESSION_ENDED, EventActor.SYSTEM, f"Session ended ({status.value.lower()})", voice_session_id=session_id)


intake_sessions = IntakeSessionRegistry()
