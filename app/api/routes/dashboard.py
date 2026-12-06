"""Manager dashboard: KPIs, latency, audit timeline (REST + live WebSocket stream)."""

import uuid

from fastapi import APIRouter, Depends, Query, WebSocket, WebSocketDisconnect
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.event_bus import DASHBOARD_TOPIC, event_bus
from app.db.session import get_db
from app.models import AgentEvent
from app.services import dashboard_metrics
from app.services.audit_trail import serialize_event
from app.services.roi import roi_report
from app.services.supplier_quality import supplier_quality_report

router = APIRouter(tags=["dashboard"])


@router.get("/dashboard/summary")
async def summary(db: AsyncSession = Depends(get_db)) -> dict:
    return await dashboard_metrics.dashboard_summary(db)


@router.get("/dashboard/latency")
async def latency(limit: int = Query(30, ge=1, le=500), db: AsyncSession = Depends(get_db)) -> dict:
    return {
        "turns": await dashboard_metrics.latency_series(db, limit),
        "tools": await dashboard_metrics.tool_latency(db),
    }


@router.get("/dashboard/events")
async def events(
    limit: int = Query(100, ge=1, le=1000),
    voice_session_id: uuid.UUID | None = None,
    event_type: str | None = None,
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    stmt = select(AgentEvent).order_by(AgentEvent.id.desc()).limit(limit)
    if voice_session_id:
        stmt = stmt.where(AgentEvent.voice_session_id == voice_session_id)
    if event_type:
        stmt = stmt.where(AgentEvent.event_type == event_type.upper())
    return [serialize_event(e) for e in (await db.execute(stmt)).scalars().all()]


@router.websocket("/dashboard/stream")
async def stream(websocket: WebSocket) -> None:
    """Pushes every audit event live: {"type": "agent_event", "event": {...}}."""
    await websocket.accept()
    async with event_bus.subscribe(DASHBOARD_TOPIC) as queue:
        try:
            while True:
                await websocket.send_json(await queue.get())
        except (WebSocketDisconnect, RuntimeError):
            return


@router.get("/insights/supplier-quality")
async def supplier_quality(
    days: int = Query(90, ge=7, le=730),
    translate: bool = Query(False, description="Translate alerts to each supplier's language with Gemini"),
    db: AsyncSession = Depends(get_db),
) -> dict:
    return await supplier_quality_report(db, days=days, translate=translate)


@router.get("/insights/roi", summary="ROI and unit economics: measured data + explicit assumptions, projected to a monthly volume")
async def roi(
    claims_per_month: int = Query(10_000, ge=1, le=10_000_000),
    manual_minutes_per_claim: float | None = Query(None, gt=0),
    staff_cost_per_hour_inr: float | None = Query(None, gt=0),
    db: AsyncSession = Depends(get_db),
) -> dict:
    return await roi_report(db, claims_per_month, manual_minutes_per_claim, staff_cost_per_hour_inr)


def _long_path(path):
    import os
    from pathlib import Path

    path = Path(path).resolve()
    prefix = chr(92) * 2 + "?" + chr(92)  # Windows extended-length path prefix
    if os.name == "nt" and not str(path).startswith(prefix):
        path = Path(prefix + str(path))
    return path


@router.get("/insights/evals", summary="Recorded eval runs (accuracy, noise robustness, latency, cost) for the proof dashboard")
async def evals_summary() -> list[dict]:
    import json
    import os
    from pathlib import Path

    root = Path(os.environ.get("EVAL_RESULTS_DIR") or Path(__file__).resolve().parents[3] / "evals" / "results")
    if not root.exists():
        return []
    runs: list[dict] = []
    for run_dir in sorted(root.iterdir()):
        summary_file = _long_path(run_dir / "summary.json")
        if not summary_file.exists():
            continue
        try:
            data = json.loads(summary_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        meta = data.get("meta", {})
        blocks = data.get("blocks", {})
        first = next(iter(blocks.values()), {}) if blocks else {}
        runs.append({
            "run_id": meta.get("run_id", run_dir.name),
            "label": meta.get("label", run_dir.name),
            "partial": bool(meta.get("partial", False)),
            "modes": meta.get("modes", []),
            "live_model": meta.get("live_model"),
            "speech_source": meta.get("speech_source", ""),
            "noise_source": meta.get("noise_source", ""),
            "blocks": {name: b.get("all", {}) for name, b in blocks.items()},
            "by_language": first.get("by_language", {}),
        })
    return runs
