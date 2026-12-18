"""Authentication dependencies: bearer access token -> current user -> role checks."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from typing import Annotated

import jwt
from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.core.db import SessionDep
from app.core.deps import SettingsDep
from app.core.errors import Forbidden, Unauthorized
from app.core.security import AccessClaims, decode_access_token
from app.modules.auth.models import Role, User

bearer = HTTPBearer(auto_error=False, description="Access token from POST /api/auth/login")


async def get_claims(
    settings: SettingsDep,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> AccessClaims:
    if credentials is None:
        raise Unauthorized("Sign in to continue.", code="NOT_AUTHENTICATED")
    try:
        return decode_access_token(credentials.credentials, settings.jwt_secret)
    except jwt.ExpiredSignatureError as exc:
        raise Unauthorized("Your session has expired.", code="TOKEN_EXPIRED") from exc
    except jwt.PyJWTError as exc:
        raise Unauthorized("Invalid access token.", code="INVALID_TOKEN") from exc


async def get_current_user(
    session: SessionDep, claims: Annotated[AccessClaims, Depends(get_claims)]
) -> User:
    user = await session.get(User, claims.user_id)
    if user is None or not user.is_active:
        raise Unauthorized("This account is not active.", code="ACCOUNT_INACTIVE")
    return user


CurrentUser = Annotated[User, Depends(get_current_user)]


def require_roles(*roles: Role) -> Callable[[User], Awaitable[User]]:
    allowed = {role.value for role in roles}

    async def dependency(user: CurrentUser) -> User:
        if user.role not in allowed:
            raise Forbidden(
                "Your account cannot do this.",
                code="FORBIDDEN",
                details={"required": sorted(allowed)},
            )
        return user

    return dependency


CustomerUser = Annotated[User, Depends(require_roles(Role.CUSTOMER))]
VendorUser = Annotated[User, Depends(require_roles(Role.VENDOR))]
AdminUser = Annotated[User, Depends(require_roles(Role.ADMIN))]


def vendor_id_of(user: User) -> uuid.UUID:
    if user.vendor_id is None:
        raise Forbidden("This account is not linked to a rental company.", code="NO_VENDOR")
    return user.vendor_id
