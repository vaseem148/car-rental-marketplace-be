from __future__ import annotations

import re
import uuid
from datetime import date, datetime
from typing import Literal

from pydantic import Field, field_validator, model_validator

from app.core.schemas import ApiModel
from app.modules.bookings.schemas import BookingListItem
from app.modules.catalog.schemas import CarDetail, CategoryCode

_IMAGE_URL = re.compile(r"^(/api/uploads/[0-9a-f-]{36}|https://images\.unsplash\.com/\S+)$")
Transmission = Literal["automatic", "manual"]
Fuel = Literal["petrol", "diesel", "hybrid", "electric"]


def _check_images(value: list[str] | None) -> list[str] | None:
    if value is None:
        return None
    for url in value:
        if not _IMAGE_URL.match(url):
            raise ValueError("Upload photos through /api/uploads first.")
    return value


def _check_features(value: list[str] | None) -> list[str] | None:
    if value is None:
        return None
    cleaned = [item.strip()[:40] for item in value if item.strip()]
    return list(dict.fromkeys(cleaned))[:20]


class CarFields(ApiModel):
    """Shared by create and update; on update every field is optional."""

    color: str | None = Field(default=None, max_length=30)
    plate_code: str | None = Field(default=None, max_length=20)
    included_km_per_day: int | None = Field(default=None, ge=0, le=2000)
    extra_km_fee_fils: int | None = Field(default=None, ge=0, le=100_000)
    refuel_fee_per_eighth_fils: int | None = Field(default=None, ge=0, le=100_000)
    deposit_fils: int | None = Field(default=None, ge=0, le=10_000_000)
    excess_fils: int | None = Field(default=None, ge=0, le=10_000_000)
    full_cdw_daily_fils: int | None = Field(default=None, ge=0, le=1_000_000)
    min_driver_age: int | None = Field(default=None, ge=18, le=35)
    features: list[str] | None = Field(default=None, max_length=30)
    images: list[str] | None = Field(default=None, max_length=10)
    description_en: str | None = Field(default=None, max_length=2000)
    description_ar: str | None = Field(default=None, max_length=2000)
    price_floor_fils: int | None = Field(default=None, gt=0)
    price_ceiling_fils: int | None = Field(default=None, gt=0)
    weekly_rate_fils: int | None = Field(default=None, gt=0)
    monthly_rate_fils: int | None = Field(default=None, gt=0)

    @field_validator("images")
    @classmethod
    def valid_images(cls, value: list[str] | None) -> list[str] | None:
        return _check_images(value)

    @field_validator("features")
    @classmethod
    def clean_features(cls, value: list[str] | None) -> list[str] | None:
        return _check_features(value)


class CarCreateIn(CarFields):
    make: str = Field(min_length=2, max_length=40)
    model: str = Field(min_length=1, max_length=60)
    year: int = Field(ge=2005, le=2030)
    category: CategoryCode
    seats: int = Field(ge=2, le=12)
    doors: int = Field(default=4, ge=2, le=5)
    transmission: Transmission = "automatic"
    fuel: Fuel = "petrol"
    location_code: str = Field(min_length=2, max_length=20)
    daily_rate_fils: int = Field(ge=1_000, le=10_000_000)

    @model_validator(mode="after")
    def rate_card_makes_sense(self) -> CarCreateIn:
        check_rate_card(
            self.daily_rate_fils,
            self.weekly_rate_fils,
            self.monthly_rate_fils,
            self.price_floor_fils,
            self.price_ceiling_fils,
        )
        return self


class CarUpdateIn(CarFields):
    daily_rate_fils: int | None = Field(default=None, ge=1_000, le=10_000_000)
    location_code: str | None = Field(default=None, min_length=2, max_length=20)
    status: Literal["active", "inactive"] | None = None


def check_rate_card(
    daily: int,
    weekly: int | None,
    monthly: int | None,
    floor: int | None,
    ceiling: int | None,
) -> None:
    if weekly is not None and weekly > 7 * daily:
        raise ValueError("The weekly rate should not exceed seven daily rates.")
    if monthly is not None and monthly > 30 * daily:
        raise ValueError("The monthly rate should not exceed thirty daily rates.")
    if floor is not None and floor > daily:
        raise ValueError("The minimum price must not be above the daily rate.")
    if ceiling is not None and ceiling < daily:
        raise ValueError("The maximum price must not be below the daily rate.")


class VendorCarOut(CarDetail):
    status: str
    plate_code: str | None
    price_floor_fils: int
    price_ceiling_fils: int
    odometer_km: int
    pending_suggestions: int
    upcoming_bookings: int
    created_at: datetime


class MaintenanceIn(ApiModel):
    start: datetime
    end: datetime
    note: str = Field(min_length=2, max_length=200)


class TimelineBlock(ApiModel):
    id: uuid.UUID
    kind: str
    status: str
    start: datetime
    end: datetime
    booking_id: uuid.UUID | None
    reference: str | None
    customer_name: str | None
    booking_status: str | None
    note: str | None


class TimelineCar(ApiModel):
    id: int
    title: str
    plate_code: str | None
    category: str
    image: str | None
    status: str
    blocks: list[TimelineBlock]


class TimelineOut(ApiModel):
    start_date: date
    end_date: date
    cleaning_buffer_minutes: int
    cars: list[TimelineCar]


class VendorProfile(ApiModel):
    id: uuid.UUID
    name: str
    slug: str
    status: str
    tagline: str | None
    brand_color: str
    commission_bps: int


class DashboardStats(ApiModel):
    active_cars: int
    pending_cars: int
    cars_out_now: int
    utilisation_30d_bps: int
    revenue_30d_fils: int
    earnings_balance_fils: int
    pending_suggestions: int
    deposits_to_settle: int
    upcoming_7d: int


class DashboardOut(ApiModel):
    vendor: VendorProfile
    stats: DashboardStats
    today_pickups: list[BookingListItem]
    today_returns: list[BookingListItem]
    to_settle: list[BookingListItem]


class UtilisationPoint(ApiModel):
    date: date
    bps: int


class RevenuePoint(ApiModel):
    month: str
    gross_fils: int
    net_fils: int
    bookings: int


class CategoryStat(ApiModel):
    category: str
    cars: int
    utilisation_bps: int
    revenue_fils: int


class TopCar(ApiModel):
    car_id: int
    title: str
    image: str | None
    bookings: int
    revenue_fils: int


class AnalyticsOut(ApiModel):
    utilisation: list[UtilisationPoint]
    revenue: list[RevenuePoint]
    categories: list[CategoryStat]
    top_cars: list[TopCar]


class LedgerLine(ApiModel):
    created_at: datetime
    kind: str
    memo: str
    amount_fils: int
    booking_reference: str | None


class EarningsOut(ApiModel):
    balance_fils: int
    rentals_fils: int
    deductions_fils: int
    refunds_fils: int
    commission_fils: int
    commission_bps: int
    lines: list[LedgerLine]
