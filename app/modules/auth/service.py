"""Registration, login and refresh-token rotation with reuse detection."""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import timedelta

import structlog
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import Conflict, Unauthorized
from app.core.security import (
    create_access_token,
    hash_password,
    hash_token,
    new_refresh_token,
    password_needs_rehash,
    verify_password,
)
from app.core.timeutil import utcnow
from app.modules.auth.models import RefreshToken, Role, User
from app.modules.auth.schemas import AccountVendor, RegisterIn, UserOut
from app.modules.catalog.models import Vendor, VendorStatus

log = structlog.get_logger(__name__)

# Verifying against a real hash when the email is unknown keeps response times equal,
# so login timing does not reveal which emails have accounts.
_DUMMY_HASH = hash_password("timing-equaliser-not-a-password-1")


@dataclass(frozen=True)
class IssuedTokens:
    user: User
    access_token: str
    refresh_token: str


def slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug or "company"


async def _unique_vendor_slug(session: AsyncSession, name: str) -> str:
    base = slugify(name)[:120]
    slug, n = base, 1
    while await session.scalar(select(Vendor.id).where(Vendor.slug == slug)):
        n += 1
        slug = f"{base}-{n}"
    return slug


async def register(session: AsyncSession, data: RegisterIn) -> User:
    email = data.email.lower()
    if await session.scalar(select(User.id).where(User.email == email)):
        raise Conflict("An account with this email already exists.", code="EMAIL_TAKEN")
    vendor_id: uuid.UUID | None = None
    if data.role == "vendor" and data.company_name:
        vendor = Vendor(
            name=data.company_name.strip(),
            slug=await _unique_vendor_slug(session, data.company_name),
            status=VendorStatus.PENDING,
            email=email,
            phone=data.phone,
        )
        session.add(vendor)
        await session.flush()
        vendor_id = vendor.id
    user = User(
        email=email,
        password_hash=hash_password(data.password),
        full_name=data.full_name.strip(),
        phone=data.phone,
        role=data.role,
        vendor_id=vendor_id,
        preferred_locale=data.preferred_locale,
    )
    session.add(user)
    await session.flush()
    return user


async def authenticate(session: AsyncSession, email: str, password: str) -> User:
    user = await session.scalar(select(User).where(User.email == email.lower()))
    if user is None:
        verify_password(_DUMMY_HASH, password)
        raise Unauthorized("Email or password is incorrect.", code="INVALID_CREDENTIALS")
    if not verify_password(user.password_hash, password):
        raise Unauthorized("Email or password is incorrect.", code="INVALID_CREDENTIALS")
    if not user.is_active:
        raise Unauthorized("This account is disabled.", code="ACCOUNT_INACTIVE")
    if password_needs_rehash(user.password_hash):
        user.password_hash = hash_password(password)
    user.last_login_at = utcnow()
    return user


async def issue_tokens(
    session: AsyncSession,
    settings: Settings,
    user: User,
    *,
    family_id: uuid.UUID | None = None,
    user_agent: str | None = None,
    ip: str | None = None,
) -> tuple[IssuedTokens, RefreshToken]:
    raw = new_refresh_token()
    record = RefreshToken(
        user_id=user.id,
        family_id=family_id or uuid.uuid4(),
        token_hash=hash_token(raw),
        expires_at=utcnow() + timedelta(days=settings.refresh_token_ttl_days),
        user_agent=(user_agent or "")[:255] or None,
        ip=ip,
    )
    session.add(record)
    await session.flush()
    access = create_access_token(
        user_id=user.id,
        role=user.role,
        vendor_id=user.vendor_id,
        secret=settings.jwt_secret,
        ttl=timedelta(minutes=settings.access_token_ttl_minutes),
    )
    return IssuedTokens(user=user, access_token=access, refresh_token=raw), record


async def rotate_refresh_token(
    session: AsyncSession,
    settings: Settings,
    raw_token: str,
    *,
    user_agent: str | None,
    ip: str | None,
) -> IssuedTokens:
    """Exchanges a refresh token for a new pair. Presenting a token that was already rotated
    (outside a short grace window for parallel tabs) revokes the whole token family."""
    now = utcnow()
    current = await session.scalar(
        select(RefreshToken)
        .where(RefreshToken.token_hash == hash_token(raw_token))
        .with_for_update()
    )
    if current is None or current.revoked_at is not None or current.expires_at <= now:
        raise Unauthorized("Please sign in again.", code="INVALID_REFRESH_TOKEN")

    if current.rotated_at is not None:
        grace = timedelta(seconds=settings.refresh_reuse_grace_seconds)
        if now - current.rotated_at > grace:
            await session.execute(
                update(RefreshToken)
                .where(
                    RefreshToken.family_id == current.family_id, RefreshToken.revoked_at.is_(None)
                )
                .values(revoked_at=now)
            )
            await session.commit()
            log.warning("refresh_token_reuse_detected", user_id=str(current.user_id))
            raise Unauthorized(
                "This session was ended for your security. Please sign in again.",
                code="REFRESH_TOKEN_REUSED",
            )

    user = await session.get(User, current.user_id)
    if user is None or not user.is_active:
        raise Unauthorized("Please sign in again.", code="INVALID_REFRESH_TOKEN")
    issued, record = await issue_tokens(
        session, settings, user, family_id=current.family_id, user_agent=user_agent, ip=ip
    )
    if current.rotated_at is None:
        current.rotated_at = now
        current.replaced_by_id = record.id
    await session.commit()
    return issued


async def revoke_family(session: AsyncSession, raw_token: str) -> None:
    current = await session.scalar(
        select(RefreshToken).where(RefreshToken.token_hash == hash_token(raw_token))
    )
    if current is None:
        return
    await session.execute(
        update(RefreshToken)
        .where(RefreshToken.family_id == current.family_id, RefreshToken.revoked_at.is_(None))
        .values(revoked_at=utcnow())
    )
    await session.commit()


async def user_out(session: AsyncSession, user: User) -> UserOut:
    vendor = await session.get(Vendor, user.vendor_id) if user.vendor_id else None
    return UserOut(
        id=user.id,
        email=user.email,
        full_name=user.full_name,
        phone=user.phone,
        role=Role(user.role),
        preferred_locale=user.preferred_locale,
        vendor=AccountVendor(id=vendor.id, name=vendor.name, slug=vendor.slug, status=vendor.status)
        if vendor
        else None,
        created_at=user.created_at,
    )
