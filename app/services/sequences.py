"""Gap-tolerant, concurrency-safe document numbering (W-2041, SR-1013, ...)."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import DocumentSequence

CLAIM_SEQUENCE = "warranty_claim"
RECOVERY_SEQUENCE = "supplier_recovery"
RECOVERY_REFERENCE_SEQUENCE = "supplier_reference"
JOB_CARD_SEQUENCE = "job_card"

DEFAULT_SEQUENCES = {
    CLAIM_SEQUENCE: ("W", 2041),
    RECOVERY_SEQUENCE: ("SR", 1013),
    RECOVERY_REFERENCE_SEQUENCE: ("SRC", 50001),
    JOB_CARD_SEQUENCE: ("J", 3001),
}


async def next_document_number(db: AsyncSession, name: str) -> str:
    """Allocate the next number. Row lock (FOR UPDATE) serialises concurrent writers on PostgreSQL."""
    stmt = select(DocumentSequence).where(DocumentSequence.name == name).with_for_update()
    seq = (await db.execute(stmt)).scalar_one_or_none()
    if seq is None:
        prefix, start = DEFAULT_SEQUENCES[name]
        seq = DocumentSequence(name=name, prefix=prefix, next_value=start)
        db.add(seq)
        await db.flush()
    value = seq.next_value
    seq.next_value = value + 1
    await db.flush()
    return f"{seq.prefix}-{value}"
