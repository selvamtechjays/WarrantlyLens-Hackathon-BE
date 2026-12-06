"""Create the schema and load synthetic demo data.

Usage:
    python -m scripts.init_db            # create tables if missing, seed if empty
    python -m scripts.init_db --reset    # drop everything, recreate and seed (fresh demo)
"""

import argparse
import asyncio

from sqlalchemy import func, select
from sqlalchemy.engine import make_url

from app.core.config import get_settings
from app.db.base import Base
from app.db.seed import seed_demo_data
from app.db.session import init_engine, session_factory
from app.models import Vehicle


async def ensure_database(url: str) -> None:
    """Create the PostgreSQL database itself if it does not exist yet."""
    parsed = make_url(url)
    if not parsed.drivername.startswith("postgresql"):
        return
    import asyncpg

    try:
        conn = await asyncpg.connect(
            user=parsed.username, password=parsed.password, host=parsed.host or "localhost",
            port=parsed.port or 5432, database="postgres",
        )
    except Exception as exc:
        print(f"Could not connect to PostgreSQL server: {exc}")
        raise
    try:
        exists = await conn.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", parsed.database)
        if not exists:
            await conn.execute(f'CREATE DATABASE "{parsed.database}"')
            print(f"Created database {parsed.database}")
    finally:
        await conn.close()


async def main(reset: bool) -> None:
    settings = get_settings()
    await ensure_database(settings.database_url)
    engine = init_engine()
    async with engine.begin() as conn:
        if reset:
            await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    async with session_factory()() as db:
        count = (await db.execute(select(func.count()).select_from(Vehicle))).scalar_one()
        if count == 0:
            summary = await seed_demo_data(db)
            print("Seeded demo data:", summary)
        else:
            print(f"Database already has {count} vehicles; skipping seed (use --reset for a fresh demo).")
    await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--reset", action="store_true", help="Drop and recreate all tables before seeding")
    asyncio.run(main(parser.parse_args().reset))
