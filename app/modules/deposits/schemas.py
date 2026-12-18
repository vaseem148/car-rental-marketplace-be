from __future__ import annotations

import re
from datetime import datetime
from typing import Literal

from pydantic import Field, field_validator

from app.core.schemas import ApiModel

_PHOTO_URL = re.compile(r"^(/api/uploads/[0-9a-f-]{36}|https://images\.unsplash\.com/\S+)$")


def _check_photos(value: list[str]) -> list[str]:
    for url in value:
        if not _PHOTO_URL.match(url):
            raise ValueError("Photos must be uploaded through /api/uploads first.")
    return value


class InspectionIn(ApiModel):
    odometer_km: int = Field(ge=0, le=2_000_000)
    fuel_eighths: int = Field(ge=0, le=8)
    photos: list[str] = Field(default_factory=list, max_length=12)
    checklist: dict[str, bool] = Field(default_factory=dict, max_length=20)
    notes: str | None = Field(default=None, max_length=1000)

    @field_validator("photos")
    @classmethod
    def photos_are_uploads(cls, value: list[str]) -> list[str]:
        return _check_photos(value)


class PickupIn(InspectionIn):
    agreement_accepted: bool
    signed_name: str = Field(min_length=2, max_length=120)
    licence_verified: bool = False


class ReturnIn(InspectionIn):
    returned_at: datetime | None = None


class ChargeIn(ApiModel):
    type: Literal["salik", "fine", "damage", "other"]
    description: str = Field(min_length=2, max_length=200)
    amount_fils: int = Field(gt=0, le=10_000_000)
    reference: str | None = Field(default=None, max_length=60)
    incurred_at: datetime | None = None
