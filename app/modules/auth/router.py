from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Cookie, Request, Response, status

from app.core.config import Settings
from app.core.db import SessionDep
from app.core.deps import SettingsDep, client_ip
from app.core.errors import Unauthorized
from app.modules.auth import service
from app.modules.auth.deps import CurrentUser
from app.modules.auth.schemas import AuthOut, LoginIn, ProfileUpdateIn, RegisterIn, UserOut

router = APIRouter(prefix="/api/auth", tags=["auth"])

REFRESH_COOKIE = "sayyara_refresh"
COOKIE_PATH = "/api/auth"


def _set_refresh_cookie(response: Response, settings: Settings, token: str) -> None:
    response.set_cookie(
        REFRESH_COOKIE,
        token,
        max_age=settings.refresh_token_ttl_days * 86_400,
        path=COOKIE_PATH,
        httponly=True,
        secure=settings.secure_cookies,
        samesite="lax",
    )


def _clear_refresh_cookie(response: Response, settings: Settings) -> None:
    response.delete_cookie(
        REFRESH_COOKIE,
        path=COOKIE_PATH,
        httponly=True,
        secure=settings.secure_cookies,
        samesite="lax",
    )


async def _auth_response(
    response: Response,
    session: SessionDep,
    settings: Settings,
    issued: service.IssuedTokens,
) -> AuthOut:
    _set_refresh_cookie(response, settings, issued.refresh_token)
    response.headers["Cache-Control"] = "no-store"
    return AuthOut(
        access_token=issued.access_token,
        expires_in=settings.access_token_ttl_minutes * 60,
        user=await service.user_out(session, issued.user),
    )


@router.post("/register", response_model=AuthOut, status_code=status.HTTP_201_CREATED)
async def register(
    body: RegisterIn,
    request: Request,
    response: Response,
    session: SessionDep,
    settings: SettingsDep,
) -> AuthOut:
    """Create a customer account, or a rental-company account (pending admin approval)."""
    user = await service.register(session, body)
    issued, _ = await service.issue_tokens(
        session,
        settings,
        user,
        user_agent=request.headers.get("user-agent"),
        ip=client_ip(request),
    )
    await session.commit()
    return await _auth_response(response, session, settings, issued)


@router.post("/login", response_model=AuthOut)
async def login(
    body: LoginIn,
    request: Request,
    response: Response,
    session: SessionDep,
    settings: SettingsDep,
) -> AuthOut:
    user = await service.authenticate(session, body.email, body.password)
    issued, _ = await service.issue_tokens(
        session,
        settings,
        user,
        user_agent=request.headers.get("user-agent"),
        ip=client_ip(request),
    )
    await session.commit()
    return await _auth_response(response, session, settings, issued)


@router.post("/refresh", response_model=AuthOut)
async def refresh(
    request: Request,
    response: Response,
    session: SessionDep,
    settings: SettingsDep,
    sayyara_refresh: Annotated[str | None, Cookie()] = None,
) -> AuthOut:
    """Rotates the httpOnly refresh cookie and returns a fresh 15-minute access token."""
    if not sayyara_refresh:
        raise Unauthorized("Please sign in.", code="NO_REFRESH_TOKEN")
    issued = await service.rotate_refresh_token(
        session,
        settings,
        sayyara_refresh,
        user_agent=request.headers.get("user-agent"),
        ip=client_ip(request),
    )
    return await _auth_response(response, session, settings, issued)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(
    session: SessionDep,
    settings: SettingsDep,
    sayyara_refresh: Annotated[str | None, Cookie()] = None,
) -> Response:
    if sayyara_refresh:
        await service.revoke_family(session, sayyara_refresh)
    response = Response(status_code=status.HTTP_204_NO_CONTENT)
    _clear_refresh_cookie(response, settings)
    return response


@router.get("/me", response_model=UserOut)
async def me(user: CurrentUser, session: SessionDep) -> UserOut:
    return await service.user_out(session, user)


@router.patch("/me", response_model=UserOut)
async def update_me(body: ProfileUpdateIn, user: CurrentUser, session: SessionDep) -> UserOut:
    if body.full_name is not None:
        user.full_name = body.full_name.strip()
    if body.phone is not None:
        user.phone = body.phone.strip() or None
    if body.preferred_locale is not None:
        user.preferred_locale = body.preferred_locale
    await session.commit()
    return await service.user_out(session, user)
