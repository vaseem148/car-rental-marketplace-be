"""Local development database: a real PostgreSQL 16 started from a data directory.

Only used when DATABASE_URL is unset. `pgserver` is a dev dependency and is imported lazily,
so production images (installed with `--no-dev`) never need it.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import normalize_database_url

log = structlog.get_logger(__name__)

# pgserver logs every pg_ctl call at INFO, also from its atexit hook; keep it quiet.
logging.getLogger("pgserver").setLevel(logging.WARNING)

_servers: dict[str, Any] = {}  # keep references so the servers live as long as the process


def start_embedded_postgres(data_dir: Path) -> str:
    """Starts (or attaches to) PostgreSQL in `data_dir` and returns its admin URL.

    With cleanup_mode="stop", pgserver stops the server when the last process using it exits.
    First start runs initdb (~8 s); later starts take a second or two."""
    try:
        from pgserver.postgres_server import get_server  # optional dev dependency
    except ImportError as exc:  # pragma: no cover - production never takes this path
        raise RuntimeError(
            "DATABASE_URL is not set and the embedded database is unavailable. "
            "Install the dev dependencies (`uv sync`) or set DATABASE_URL."
        ) from exc

    key = str(data_dir.resolve())
    if key not in _servers:
        data_dir.mkdir(parents=True, exist_ok=True)
        log.info("embedded_postgres_starting", data_dir=key)
        _servers[key] = get_server(key, cleanup_mode="stop")
    uri: str = _servers[key].get_uri()
    return uri


async def ensure_database(admin_url: str, name: str) -> str:
    """Creates database `name` on the server behind `admin_url` if needed; returns its URL."""
    url = normalize_database_url(admin_url)
    engine = create_async_engine(url, isolation_level="AUTOCOMMIT")
    try:
        async with engine.connect() as conn:
            exists = await conn.scalar(
                text("SELECT 1 FROM pg_database WHERE datname = :name"), {"name": name}
            )
            if not exists:
                await conn.execute(text(f'CREATE DATABASE "{name}"'))
    finally:
        await engine.dispose()
    base, _, _ = url.rpartition("/")
    return f"{base}/{name}"
