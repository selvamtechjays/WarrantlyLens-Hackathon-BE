import os

os.environ.setdefault("GEMINI_API_KEY", "")
os.environ["RECOVERY_PLANNER"] = "rules"  # deterministic, no AI cost
os.environ["RECOVERY_AUTO_RUN"] = "false"  # tests run the recovery agent explicitly

import httpx
import pytest_asyncio

from app.core.auth import Principal, issue_token
from app.db.base import Base
from app.db.seed import seed_demo_data
from app.db.session import init_engine, session_factory
from app.main import create_app


@pytest_asyncio.fixture
async def client(tmp_path):
    engine = init_engine(f"sqlite+aiosqlite:///{tmp_path / 'test.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with session_factory()() as db:
        await seed_demo_data(db)
    app = create_app()
    # Tests act as one user holding every role; role checks have their own tests.
    token = issue_token(Principal("tester", "Test User", ["showroom", "mechanic", "manufacturer"], "", "M-101"))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test/api/v1",
                                 headers={"Authorization": f"Bearer {token}"}) as c:
        yield c
    await engine.dispose()
