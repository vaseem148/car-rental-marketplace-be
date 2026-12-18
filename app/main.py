"""FastAPI application factory and lifespan.

Startup: resolve the database (DATABASE_URL, or an embedded PostgreSQL in development), apply
migrations, seed demo data into an empty database, then start the background job runner.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import structlog
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from sqlalchemy import text

from app import models  # noqa: F401  (registers every table on Base.metadata)
from app.ai.client import ClaudeVision
from app.core.config import Settings, get_settings, normalize_database_url
from app.core.db import Database
from app.core.embedded_pg import ensure_database, start_embedded_postgres
from app.core.errors import install_error_handlers
from app.core.jobs import JobRunner
from app.core.logging import configure_logging
from app.core.middleware import RateLimitMiddleware, RequestContextMiddleware
from app.core.migrate import upgrade_to_head
from app.modules.admin.router import router as admin_router
from app.modules.auth.router import router as auth_router
from app.modules.bookings.router import router as bookings_router
from app.modules.catalog.router import router as catalog_router
from app.modules.licence.router import router as licence_router
from app.modules.payments.gateway import build_gateway
from app.modules.uploads.router import router as uploads_router
from app.modules.vendor.fleet import router as vendor_fleet_router
from app.modules.vendor.insights import router as vendor_insights_router
from app.modules.vendor.operations import public_router as damage_samples_router
from app.modules.vendor.operations import router as vendor_operations_router
from app.seed import seed_if_empty

log = structlog.get_logger("sayyara")

DESCRIPTION = """
**Sayyara** is a multi-vendor car rental marketplace for the UAE.

- **No double booking, enforced by PostgreSQL**: an exclusion constraint on
  `tstzrange` periods (including a cleaning buffer) rejects overlapping bookings.
- **AI driving-licence scan** and **AI damage check** with Claude vision, with manual and
  demo fallbacks when no credentials are configured.
- **Dynamic pricing** from a demand forecast and a UAE events calendar.
- **Security deposits** as card holds with partial capture, and a double-entry ledger.

Money is always an integer number of **fils** (AED 1 = 100 fils). Errors look like
`{"error": {"code", "message", "details"}}`.
"""


async def resolve_database_url(settings: Settings) -> str:
    if settings.database_url:
        return normalize_database_url(settings.database_url)
    admin_url = await asyncio.to_thread(start_embedded_postgres, settings.embedded_pg_dir)
    return await ensure_database(admin_url, "sayyara")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings: Settings = app.state.settings
    url = await resolve_database_url(settings)
    if settings.run_migrations:
        await upgrade_to_head(url)
    db = Database(url, pool_size=settings.db_pool_size)
    app.state.db = db
    # Seeding runs in the background so the server answers health checks at once, even on a
    # small instance where the first seed takes minutes. It commits in one transaction.
    seeding = asyncio.create_task(_seed(db, settings)) if settings.seed_on_startup else None
    app.state.seeding = seeding
    runner = JobRunner(db, settings)
    if settings.jobs_enabled:
        runner.start()
    log.info(
        "api_started",
        env=settings.env,
        ai=app.state.vision.status(),
        payments=app.state.gateway.name,
        embedded_db=settings.database_url is None,
    )
    try:
        yield
    finally:
        if seeding is not None and not seeding.done():
            seeding.cancel()
            await asyncio.gather(seeding, return_exceptions=True)
        await runner.stop()
        await db.dispose()


async def _seed(db: Database, settings: Settings) -> None:
    try:
        await seed_if_empty(db, settings)
    except Exception:  # logged; the next start tries again (the seed is all-or-nothing)
        log.exception("seed_failed")


def create_app(settings: Settings | None = None, *, use_lifespan: bool = True) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level, json_logs=settings.json_logs)

    app = FastAPI(
        title="Sayyara API",
        version=settings.version,
        description=DESCRIPTION,
        docs_url="/api/docs",
        redoc_url=None,
        openapi_url="/api/openapi.json",
        lifespan=lifespan if use_lifespan else None,
    )
    app.state.settings = settings
    app.state.vision = ClaudeVision(settings)
    app.state.gateway = build_gateway(settings)

    install_error_handlers(app)
    app.add_middleware(
        RateLimitMiddleware,
        enabled=lambda: settings.rate_limit_enabled,
        per_minute=settings.rate_limit_per_minute,
        auth_per_minute=settings.auth_rate_limit_per_minute,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Request-ID", "Idempotent-Replayed", "Retry-After"],
    )
    app.add_middleware(RequestContextMiddleware)

    for router in (
        auth_router,
        catalog_router,
        bookings_router,
        licence_router,
        uploads_router,
        vendor_fleet_router,
        vendor_operations_router,
        vendor_insights_router,
        damage_samples_router,
        admin_router,
    ):
        app.include_router(router)

    @app.get("/api/health", tags=["ops"])
    async def health(request: Request) -> JSONResponse:
        """Liveness and readiness: database reachable and migrations applied."""
        body: dict[str, Any] = {"status": "ok", "version": settings.version}
        try:
            async with request.app.state.db.engine.connect() as connection:
                body["migration"] = await connection.scalar(
                    text("SELECT version_num FROM alembic_version")
                )
            body["database"] = "ok"
        except Exception as exc:  # report, do not crash the health check
            log.warning("health_db_error", error=type(exc).__name__)
            body.update(status="degraded", database="unreachable")
            return JSONResponse(body, status_code=503)
        seeding = getattr(request.app.state, "seeding", None)
        body["seeding"] = seeding is not None and not seeding.done()
        body["ai"] = request.app.state.vision.status()
        body["payments"] = request.app.state.gateway.name
        return JSONResponse(body)

    @app.get("/metrics", include_in_schema=False)
    async def metrics() -> Response:
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    @app.get("/", include_in_schema=False)
    async def root() -> dict[str, str]:
        return {"name": "Sayyara API", "docs": "/api/docs", "health": "/api/health"}

    return app


app = create_app()
