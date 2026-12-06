"""Batch traceability and per-claim performance endpoints."""

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_db
from app.services import batch_traceability
from app.services.batch_traceability import TraceabilityNotFound
from app.services.performance_metrics import performance_report

router = APIRouter(tags=["traceability"])


@router.get("/traceability/batches", summary="Failure rate for every part batch, worst first")
async def batches(part_number: str | None = None, min_fitted: int = Query(1, ge=1), db: AsyncSession = Depends(get_db)) -> list[dict]:
    return await batch_traceability.batch_summary(db, part_number=part_number, min_fitted=min_fitted)


@router.get("/traceability/batches/{batch_code}", summary="Forward trace: vehicles, failures, at-risk list, recovery")
async def batch(batch_code: str, part_number: str | None = None, db: AsyncSession = Depends(get_db)) -> dict:
    try:
        return await batch_traceability.trace_batch(db, batch_code, part_number)
    except TraceabilityNotFound as exc:
        raise HTTPException(404, str(exc)) from exc


@router.get("/traceability/vehicles/{identifier}", summary="Reverse trace: vehicle part -> supplier, batch, serial, contract")
async def vehicle_part(identifier: str, part: str = Query(..., examples=["starter motor"]), db: AsyncSession = Depends(get_db)) -> dict:
    try:
        return await batch_traceability.trace_vehicle_part(db, identifier, part)
    except TraceabilityNotFound as exc:
        raise HTTPException(404, str(exc)) from exc


@router.get("/dashboard/performance", summary="Per-claim cost and latency percentiles")
async def performance(channel: str | None = Query(None, description="voice | api | eval-text | eval-audio"), db: AsyncSession = Depends(get_db)) -> dict:
    return await performance_report(db, channel)
