"""Supplier Quality Insights: detect batches failing early and summarise them per supplier.

Statistics are computed in code; Gemini is used only (optionally) to translate the summary into
the supplier's preferred language.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import get_settings, gemini_configured, make_genai_client
from app.models import SupplierContract, WarrantyClaim
from app.models.enums import ClaimStatus

logger = logging.getLogger(__name__)

MIN_FAILURES_TO_FLAG = 2
EARLY_FAILURE_RATIO = 0.6  # average km at failure below 60% of contracted coverage


async def supplier_quality_report(db: AsyncSession, days: int = 90, translate: bool = False) -> dict:
    since = date.today() - timedelta(days=days)
    stmt = (
        select(WarrantyClaim)
        .options(
            selectinload(WarrantyClaim.supplier),
            selectinload(WarrantyClaim.part),
            selectinload(WarrantyClaim.component),
        )
        .where(
            WarrantyClaim.repair_date >= since,
            WarrantyClaim.status.in_([ClaimStatus.FILED.value, ClaimStatus.PENDING_REVIEW.value]),
        )
    )
    claims = list((await db.execute(stmt)).scalars().all())
    contracts = list((await db.execute(select(SupplierContract))).scalars().all())
    coverage = {(c.supplier_id, c.part_category): c.coverage_km for c in contracts}

    groups: dict[tuple, list[WarrantyClaim]] = defaultdict(list)
    for claim in claims:
        groups[(claim.supplier_id, claim.part_id, claim.batch_code)].append(claim)

    suppliers: dict[str, dict] = {}
    for (supplier_id, _part_id, batch), items in groups.items():
        first = items[0]
        known_km = [c.odometer_km for c in items if c.odometer_km is not None]
        avg_km = round(sum(known_km) / len(known_km)) if known_km else 0
        avg_months = round(
            sum((c.repair_date - c.component.fitted_on).days for c in items) / len(items) / 30.4, 1
        )
        coverage_km = coverage.get((supplier_id, first.part.category))
        early = coverage_km is not None and avg_km < coverage_km * EARLY_FAILURE_RATIO
        flagged = len(items) >= MIN_FAILURES_TO_FLAG and early
        entry = suppliers.setdefault(
            first.supplier.code,
            {
                "supplier_code": first.supplier.code,
                "supplier_name": first.supplier.name,
                "preferred_language": first.supplier.preferred_language,
                "batches": [],
            },
        )
        entry["batches"].append(
            {
                "part_name": first.part.name,
                "part_number": first.part.part_number,
                "batch_code": batch,
                "failures": len(items),
                "average_km_at_failure": avg_km,
                "average_months_in_service": avg_months,
                "contract_coverage_km": coverage_km,
                "early_failure_flag": flagged,
                "claim_numbers": sorted(c.claim_number for c in items),
            }
        )

    for entry in suppliers.values():
        entry["batches"].sort(key=lambda b: (not b["early_failure_flag"], -b["failures"]))
        flagged = [b for b in entry["batches"] if b["early_failure_flag"]]
        if flagged:
            lines = [
                f"Batch {b['batch_code']} {b['part_name']} ({b['part_number']}): {b['failures']} failures, "
                f"average {b['average_km_at_failure']:,} km and {b['average_months_in_service']} months in service, "
                f"well below the contracted {b['contract_coverage_km']:,} km."
                for b in flagged
            ]
            entry["summary_en"] = (
                f"Quality alert for {entry['supplier_name']} (last {days} days): " + " ".join(lines) +
                " Please investigate root cause and share a corrective action plan."
            )
        else:
            entry["summary_en"] = f"No early-failure patterns detected for {entry['supplier_name']} in the last {days} days."
        entry["summary_local"] = None
        if translate and flagged and entry["preferred_language"].lower() != "english":
            entry["summary_local"] = await _translate(entry["summary_en"], entry["preferred_language"])

    return {
        "period_days": days,
        "generated_on": date.today().isoformat(),
        "suppliers": sorted(suppliers.values(), key=lambda s: s["supplier_code"]),
    }


async def _translate(text: str, language: str) -> str | None:
    settings = get_settings()
    if not gemini_configured(settings):
        return None
    try:
        from google import genai

        client = make_genai_client(settings)
        response = await client.aio.models.generate_content(
            model=settings.gemini_text_model,
            contents=(
                f"Translate this supplier quality notice into {language}. Keep all part numbers, batch codes "
                f"and numbers exactly as written. Return only the translation.\n\n{text}"
            ),
        )
        return (response.text or "").strip() or None
    except Exception:
        logger.exception("Translation to %s failed", language)
        return None
