"""WarrantyLens API entry point."""

import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from sqlalchemy import func, select, text

from app.api.deps import current_user, staff_user
from app.api.routes import agent, approvals, auth, claims, dashboard, operations, recovery, reference, supplier, traceability, voice
from app.core.config import get_settings, gemini_configured
from app.core.logging import configure_logging
from app.db.base import Base
from app.db.session import get_engine, init_engine, session_factory

STATIC_DIR = Path(__file__).parent / "static"
# React build (frontend/dist). Override with FRONTEND_DIST, e.g. /srv/frontend/dist in the container.
FRONTEND_DIST = Path(os.environ.get("FRONTEND_DIST") or Path(__file__).resolve().parents[2] / "frontend" / "dist")


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    configure_logging(settings.log_level)
    engine = init_engine()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)  # idempotent; use scripts/init_db.py to reset + seed
    from app.db.seed import ensure_supplier_logins, seed_demo_data
    from app.models import Mechanic

    async with session_factory()() as db:
        if settings.seed_on_startup and not (await db.execute(select(func.count()).select_from(Mechanic))).scalar_one():
            await seed_demo_data(db)
        await ensure_supplier_logins(db)  # one login per supplier company; adds only the missing ones
    yield
    await engine.dispose()


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title="WarrantyLens API",
        version="1.0.0",
        description="Voice-first warranty claim capture and supplier cost recovery, powered by the Gemini Live API.",
        lifespan=lifespan,
    )
    app.add_middleware(
        CORSMiddleware, allow_origins=settings.cors_origins, allow_credentials=True, allow_methods=["*"], allow_headers=["*"]
    )
    # Login and the voice socket (token in the query string) handle auth themselves; everything else needs a signed-in user.
    app.include_router(auth.router, prefix=settings.api_prefix)
    app.include_router(voice.router, prefix=settings.api_prefix)
    for router in (agent.router, claims.router, approvals.router, dashboard.router, operations.router, recovery.router,
                   reference.router, traceability.router):
        app.include_router(router, prefix=settings.api_prefix, dependencies=[Depends(staff_user)])
    app.include_router(supplier.router, prefix=settings.api_prefix, dependencies=[Depends(current_user)])

    @app.get("/health", tags=["system"])
    async def health() -> dict:
        db_ok = True
        try:
            async with get_engine().connect() as conn:
                await conn.execute(text("SELECT 1"))
        except Exception:
            db_ok = False
        return {
            "status": "ok" if db_ok else "degraded",
            "database": db_ok,
            "gemini_configured": gemini_configured(settings),
            "live_model": settings.gemini_live_model,
        }

    @app.get("/console", include_in_schema=False)
    async def console() -> FileResponse:
        return FileResponse(STATIC_DIR / "console.html")

    index_html = FRONTEND_DIST / "index.html"

    @app.get("/{path:path}", include_in_schema=False)
    async def spa(path: str) -> FileResponse:
        """Serve the React app: real files from dist, everything else falls back to index.html."""
        if path.startswith(("api/", "docs", "openapi")):
            from fastapi import HTTPException

            raise HTTPException(status_code=404)
        if not index_html.exists():
            return FileResponse(STATIC_DIR / "console.html")
        if path:
            candidate = (FRONTEND_DIST / path).resolve()
            if FRONTEND_DIST.resolve() in candidate.parents:
                if os.name == "nt":  # hashed asset names can push Windows paths past MAX_PATH
                    candidate = Path(chr(92) * 2 + "?" + chr(92) + str(candidate))
                if candidate.is_file():
                    return FileResponse(candidate)
        return FileResponse(index_html, headers={"Cache-Control": "no-cache"})

    return app


app = create_app()
