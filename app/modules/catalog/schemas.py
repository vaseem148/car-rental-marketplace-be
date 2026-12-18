from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Literal

from pydantic import Field

from app.core.schemas import ApiModel

CategoryCode = Literal["economy", "compact", "suv", "luxury", "sports", "van"]
InsurancePlanCode = Literal["standard", "full"]
ExtraCode = Literal["child_seat", "additional_driver", "gps"]
SortCode = Literal["recommended", "price_asc", "price_desc", "rating"]


class LocationOut(ApiModel):
    id: int
    code: str
    name_en: str
    name_ar: str
    kind: str
    emirate: str
    lat: float
    lng: float


class VendorPublic(ApiModel):
    id: uuid.UUID
    name: str
    slug: str
    tagline: str | None
    brand_color: str


class PriceSummary(ApiModel):
    rental_days: int
    base_fils: int
    average_daily_fils: int
    delivery_fils: int
    collection_fils: int
    total_fils: int
    savings_fils: int
    tier: str
    dynamic: bool


class CarSummary(ApiModel):
    id: int
    make: str
    model: str
    year: int
    title: str
    category: str
    seats: int
    doors: int
    transmission: str
    fuel: str
    color: str | None
    images: list[str]
    photo_is_representative: bool
    features: list[str]
    daily_rate_fils: int
    deposit_fils: int
    excess_fils: int
    full_cdw_daily_fils: int
    min_driver_age: int
    rating_avg: float | None
    review_count: int
    location: LocationOut
    vendor: VendorPublic
    price: PriceSummary | None = None


class CarDetail(CarSummary):
    weekly_rate_fils: int
    monthly_rate_fils: int
    included_km_per_day: int
    extra_km_fee_fils: int
    refuel_fee_per_eighth_fils: int
    description_en: str | None
    description_ar: str | None


class CategoryFacet(ApiModel):
    code: str
    count: int


class SearchOut(ApiModel):
    items: list[CarSummary]
    total: int
    page: int
    page_size: int
    category_counts: list[CategoryFacet]
    rental_days: int | None


class ExtraOut(ApiModel):
    code: str
    per_day_fils: int
    cap_fils: int
    max_quantity: int


class CategoryMeta(ApiModel):
    code: str
    count: int
    from_daily_fils: int | None
    min_driver_age: int


class MetaOut(ApiModel):
    locations: list[LocationOut]
    categories: list[CategoryMeta]
    extras: list[ExtraOut]
    vat_bps: int
    hold_minutes: int
    cleaning_buffer_minutes: int
    free_cancellation_hours: int
    deposit_release_days: int
    min_lead_minutes: int
    max_rental_days: int


class ExtraIn(ApiModel):
    code: ExtraCode
    quantity: int = Field(default=1, ge=1, le=2)


class RentalRequest(ApiModel):
    pickup_location: str = Field(min_length=2, max_length=20, examples=["DXB_T3"])
    return_location: str | None = Field(default=None, max_length=20)
    pickup_at: datetime
    return_at: datetime
    insurance_plan: InsurancePlanCode = "standard"
    extras: list[ExtraIn] = Field(default_factory=list, max_length=3)


class QuoteLineOut(ApiModel):
    code: str
    quantity: int
    unit_fils: int
    amount_fils: int


class DayRateOut(ApiModel):
    date: date
    rate_fils: int
    dynamic: bool


class QuoteOut(ApiModel):
    car_id: int
    available: bool
    unavailable_reason: str | None = None
    pickup_at: datetime
    return_at: datetime
    pickup_location: LocationOut
    return_location: LocationOut
    insurance_plan: str
    rental_days: int
    day_rates: list[DayRateOut]
    list_price_fils: int
    base_fils: int
    savings_fils: int
    tier: str
    lines: list[QuoteLineOut]
    subtotal_fils: int
    vat_fils: int
    total_fils: int
    average_daily_fils: int
    deposit_fils: int
    excess_fils: int
    included_km: int
    extra_km_fee_fils: int
    free_cancellation_until: datetime


class BusyRange(ApiModel):
    start: datetime
    end: datetime
    kind: str


class AvailabilityOut(ApiModel):
    car_id: int
    start_date: date
    end_date: date
    busy: list[BusyRange]
    fully_booked_dates: list[date]
    partially_booked_dates: list[date]
    day_rates: list[DayRateOut]
    cleaning_buffer_minutes: int


class ReviewOut(ApiModel):
    id: uuid.UUID
    rating: int
    comment: str | None
    author: str
    created_at: datetime
