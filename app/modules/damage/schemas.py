from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from app.core.schemas import ApiModel

DamageType = Literal["scratch", "dent", "crack", "chip", "scuff", "broken", "missing", "other"]
Severity = Literal["minor", "moderate", "severe"]


class DetectedDamage(BaseModel):
    """One new damage item, as Claude reports it (structured output, internal)."""

    location: str = Field(description="Where on the car, e.g. 'rear bumper, left corner'.")
    damage_type: DamageType
    severity: Severity
    description: str = Field(description="One short sentence a customer would understand.")
    confidence: float = Field(description="0 to 1: how sure you are this damage is new.")


class DamageAssessment(BaseModel):
    same_vehicle_and_angle: bool = Field(
        description="True if both photos show the same car from roughly the same angle."
    )
    summary: str = Field(description="One or two sentences for the rental company.")
    new_damage: list[DetectedDamage] = Field(
        description="Damage visible in the RETURN photo that is not in the PICKUP photo."
    )


class DamageCheckIn(ApiModel):
    pickup_upload_id: uuid.UUID | None = None
    return_upload_id: uuid.UUID | None = None
    angle: str = Field(default="rear-left", min_length=2, max_length=30)
    demo: bool = False


class DamageFindingOut(ApiModel):
    id: uuid.UUID
    location: str
    damage_type: str
    severity: str
    description: str
    estimate_min_fils: int
    estimate_max_fils: int
    confidence: float
    status: str
    amount_fils: int | None
    decided_at: datetime | None


class DamageReportOut(ApiModel):
    id: uuid.UUID
    source: str
    angle: str
    summary: str
    model: str | None
    pickup_image: str | None
    return_image: str | None
    created_at: datetime
    findings: list[DamageFindingOut]


class ConfirmFindingIn(ApiModel):
    amount_fils: int = Field(gt=0, le=50_000_000)
