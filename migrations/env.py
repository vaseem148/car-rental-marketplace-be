"""Alembic environment (async, asyncpg).

The URL comes from the caller (`config.attributes["database_url"]`, used by the app on
startup) or, from the CLI, from DATABASE_URL / the embedded development database.
A transaction-independent advisory lock makes concurrent migrators wait for each other.
"""

from __future__ import annotations

import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy import Connection, pool, text
from sqlalchemy.ext.asyncio import create_async_engine

from app.models import Base

MIGRATION_LOCK_KEY = 7_272_727  # arbitrary, constant across deployments

config = context.config
target_metadata = Base.metadata


def _database_url() -> str:
    url = config.attributes.get("database_url")
    if url:
        return str(url)
    # CLI usage: `uv run alembic upgrade head`
    if config.config_file_name is not None:
        fileConfig(config.config_file_name, disable_existing_loggers=False)
    from app.core.config import get_settings, normalize_database_url

    settings = get_settings()
    if settings.database_url:
        return normalize_database_url(settings.database_url)
    from app.core.embedded_pg import ensure_database, start_embedded_postgres

    admin_url = start_embedded_postgres(settings.embedded_pg_dir)
    return asyncio.run(ensure_database(admin_url, "sayyara"))


def _include_object(
    obj: object, name: str | None, type_: str, reflected: bool, compare_to: object
) -> bool:
    # The exclusion constraint and its index are managed by hand in the migrations.
    return not (type_ == "index" and name and name.startswith("ex_"))


def run_migrations_offline() -> None:
    context.configure(
        url=_database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        compare_type=True,
        include_object=_include_object,
    )
    with context.begin_transaction():
        context.run_migrations()


def _run(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
        include_object=_include_object,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_migrations_online(url: str) -> None:
    engine = create_async_engine(url, poolclass=pool.NullPool)
    async with engine.connect() as connection:
        await connection.execute(text("SELECT pg_advisory_lock(:key)"), {"key": MIGRATION_LOCK_KEY})
        await connection.commit()
        try:
            await connection.run_sync(_run)
            await connection.commit()
        finally:
            await connection.execute(
                text("SELECT pg_advisory_unlock(:key)"), {"key": MIGRATION_LOCK_KEY}
            )
            await connection.commit()
    await engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_migrations_online(_database_url()))
