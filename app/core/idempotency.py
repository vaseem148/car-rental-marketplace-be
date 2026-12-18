"""`Idempotency-Key` support for booking creation and payments.

The key is inserted at the *start* of the request's transaction. A concurrent duplicate blocks
on the unique index until the first request finishes: if it committed, the stored response is
replayed; if it rolled back (for example a 409), the duplicate simply runs again. Only
successful responses are ever stored, because failures roll the key back with everything else.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import timedelta
from typing import Annotated, Any

from fastapi import Depends, Header
from fastapi.responses import JSONResponse
from sqlalchemy import ForeignKey, SmallInteger, String, UniqueConstraint, delete, select, update
from sqlalchemy.dialects.postgresql import JSONB, UUID, insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, Timestamped, UUIDPk
from app.core.errors import AppError, Conflict, Unprocessable
from app.core.jobs import JobContext, job_handler

HEADER = "Idempotency-Key"
REPLAY_HEADER = "Idempotent-Replayed"
_KEY = re.compile(r"^[A-Za-z0-9._:-]{8,100}$")
RETENTION = timedelta(hours=24)


class IdempotencyKey(UUIDPk, Timestamped, Base):
    __tablename__ = "idempotency_keys"
    __table_args__ = (UniqueConstraint("user_id", "scope", "key"),)

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE")
    )
    scope: Mapped[str] = mapped_column(String(80))
    key: Mapped[str] = mapped_column(String(100))
    request_hash: Mapped[str] = mapped_column(String(64))
    response_status: Mapped[int] = mapped_column(SmallInteger)
    response_body: Mapped[dict[str, Any]] = mapped_column(JSONB)


async def require_idempotency_key(
    idempotency_key: Annotated[str | None, Header(alias=HEADER)] = None,
) -> str:
    if not idempotency_key:
        raise AppError(
            f"Send an {HEADER} header (for example a UUID) so retries are safe.",
            code="IDEMPOTENCY_KEY_REQUIRED",
        )
    if not _KEY.match(idempotency_key):
        raise AppError(
            f"{HEADER} must be 8-100 characters of letters, digits, '.', '_', ':' or '-'.",
            code="IDEMPOTENCY_KEY_INVALID",
        )
    return idempotency_key


IdempotencyKeyDep = Annotated[str, Depends(require_idempotency_key)]


def request_fingerprint(payload: Any) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


async def begin(
    session: AsyncSession, *, user_id: uuid.UUID, scope: str, key: str, payload: Any
) -> JSONResponse | None:
    """Claims the key for this transaction, or returns the stored response to replay."""
    fingerprint = request_fingerprint(payload)
    inserted = await session.scalar(
        insert(IdempotencyKey)
        .values(
            user_id=user_id,
            scope=scope,
            key=key,
            request_hash=fingerprint,
            response_status=0,
            response_body={},
        )
        .on_conflict_do_nothing(index_elements=["user_id", "scope", "key"])
        .returning(IdempotencyKey.id)
    )
    if inserted is not None:
        return None

    existing = await session.scalar(
        select(IdempotencyKey).where(
            IdempotencyKey.user_id == user_id,
            IdempotencyKey.scope == scope,
            IdempotencyKey.key == key,
        )
    )
    if existing is None or existing.response_status == 0:
        raise Conflict(
            "A request with this Idempotency-Key is still in progress.",
            code="IDEMPOTENCY_IN_PROGRESS",
        )
    if existing.request_hash != fingerprint:
        raise Unprocessable(
            "This Idempotency-Key was already used for a different request.",
            code="IDEMPOTENCY_KEY_REUSED",
        )
    return JSONResponse(
        existing.response_body,
        status_code=existing.response_status,
        headers={REPLAY_HEADER: "true"},
    )


async def complete(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    scope: str,
    key: str,
    status_code: int,
    body: dict[str, Any],
) -> None:
    """Stores the response in the same transaction as the work it describes."""
    await session.execute(
        update(IdempotencyKey)
        .where(
            IdempotencyKey.user_id == user_id,
            IdempotencyKey.scope == scope,
            IdempotencyKey.key == key,
        )
        .values(response_status=status_code, response_body=body)
    )


@job_handler("purge_idempotency_keys", every_seconds=3600)
async def purge_idempotency_keys(ctx: JobContext, _: dict[str, Any]) -> None:
    await ctx.session.execute(
        delete(IdempotencyKey).where(IdempotencyKey.created_at < ctx.now - RETENTION)
    )
