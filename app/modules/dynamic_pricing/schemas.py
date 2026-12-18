from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Any

from pydantic import Field, model_validator

from app.core.schemas import ApiModel
from app.modules.catalog.schemas import CategoryCode


class SuggestionOut(ApiModel):
    id: uuid.UUID
    car_id: int
    car_title: str
    car_image: str | None
    category: str
    start_date: date
    end_date: date
    current_rate_fils: int
    suggested_rate_fils: int
    change_bps: int
    forecast_utilisation_bps: int
    reasons: list[dict[str, Any]]
    explanation: str
    status: str
    created_at: datetime
    decided_at: datetime | None


class RefreshOut(ApiModel):
    created: int


class ForecastPoint(ApiModel):
    date: date
    forecast_bps: int
    on_books_bps: int
    last_year_bps: int
    events: list[str]


class ForecastOut(ApiModel):
    category: str
    fleet_size: int
    points: list[ForecastPoint]


class MarketEventOut(ApiModel):
    id: uuid.UUID
    name_en: str
    name_ar: str
    starts_on: date
    ends_on: date
    uplift_bps: int
    categories: list[str] | None


class MarketEventIn(ApiModel):
    name_en: str = Field(min_length=2, max_length=80)
    name_ar: str = Field(min_length=2, max_length=80)
    starts_on: date
    ends_on: date
    uplift_bps: int = Field(ge=-5000, le=10_000)
    categories: list[CategoryCode] | None = None

    @model_validator(mode="after")
    def ordered(self) -> MarketEventIn:
        if self.ends_on < self.starts_on:
            raise ValueError("The event must end on or after its start date.")
        return self
