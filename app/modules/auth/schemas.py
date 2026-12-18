from __future__ import annotations

import re
import uuid
from datetime import datetime
from typing import Literal

from pydantic import EmailStr, Field, field_validator, model_validator

from app.core.schemas import ApiModel


def _strong_enough(password: str) -> str:
    if not (re.search(r"[A-Za-z]", password) and re.search(r"\d", password)):
        raise ValueError("Use at least one letter and one number.")
    return password


class RegisterIn(ApiModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)
    full_name: str = Field(min_length=2, max_length=120)
    phone: str | None = Field(default=None, max_length=32)
    role: Literal["customer", "vendor"] = "customer"
    company_name: str | None = Field(default=None, min_length=2, max_length=120)
    preferred_locale: Literal["en", "ar"] = "en"

    @field_validator("password")
    @classmethod
    def check_password(cls, value: str) -> str:
        return _strong_enough(value)

    @model_validator(mode="after")
    def company_for_vendors(self) -> RegisterIn:
        if self.role == "vendor" and not self.company_name:
            raise ValueError("Rental companies need a company name.")
        return self


class LoginIn(ApiModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=128)


class AccountVendor(ApiModel):
    id: uuid.UUID
    name: str
    slug: str
    status: str


class UserOut(ApiModel):
    id: uuid.UUID
    email: str
    full_name: str
    phone: str | None
    role: str
    preferred_locale: str
    vendor: AccountVendor | None = None
    created_at: datetime


class AuthOut(ApiModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"  # noqa: S105 - not a secret
    expires_in: int
    user: UserOut


class ProfileUpdateIn(ApiModel):
    full_name: str | None = Field(default=None, min_length=2, max_length=120)
    phone: str | None = Field(default=None, max_length=32)
    preferred_locale: Literal["en", "ar"] | None = None
