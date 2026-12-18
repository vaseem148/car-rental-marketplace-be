from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Query
from sqlalchemy import select

from app.core.db import SessionDep
from app.core.deps import SettingsDep
from app.core.timeutil import dubai_today, utcnow
from app.modules.auth.models import User
from app.modules.catalog import service
from app.modules.catalog.schemas import (
    AvailabilityOut,
    CarDetail,
    CategoryCode,
    LocationOut,
    MetaOut,
    QuoteOut,
    RentalRequest,
    ReviewOut,
    SearchOut,
    SortCode,
)
from app.modules.reviews.models import Review

router = APIRouter(prefix="/api", tags=["catalog"])


@router.get("/meta", response_model=MetaOut)
async def get_meta(session: SessionDep, settings: SettingsDep) -> MetaOut:
    """Locations, categories, extras and the business rules the UI explains to customers."""
    return await service.meta(session, settings)


@router.get("/locations", response_model=list[LocationOut])
async def list_locations(session: SessionDep) -> list[LocationOut]:
    locations = await service.locations_by_code(session)
    return [service.location_out(location) for location in locations.values()]


@router.get("/cars", response_model=SearchOut)
async def search_cars(
    session: SessionDep,
    settings: SettingsDep,
    pickup_location: Annotated[str | None, Query(alias="pickupLocation", max_length=20)] = None,
    return_location: Annotated[str | None, Query(alias="returnLocation", max_length=20)] = None,
    pickup_at: Annotated[datetime | None, Query(alias="pickupAt")] = None,
    return_at: Annotated[datetime | None, Query(alias="returnAt")] = None,
    category: CategoryCode | None = None,
    min_daily_fils: Annotated[int | None, Query(alias="minDailyFils", ge=0)] = None,
    max_daily_fils: Annotated[int | None, Query(alias="maxDailyFils", ge=0)] = None,
    seats: Annotated[int | None, Query(ge=1, le=12)] = None,
    transmission: Annotated[str | None, Query(pattern="^(automatic|manual)$")] = None,
    vendor: Annotated[str | None, Query(max_length=140)] = None,
    q: Annotated[str | None, Query(max_length=60)] = None,
    sort: SortCode = "recommended",
    page: Annotated[int, Query(ge=1, le=500)] = 1,
    page_size: Annotated[int, Query(alias="pageSize", ge=1, le=48)] = 12,
) -> SearchOut:
    """Search the fleet. With `pickupAt`/`returnAt` only cars free for the whole rental
    (including the cleaning buffer) are returned, each with a priced quote."""
    params = service.SearchParams(
        pickup_location=pickup_location,
        return_location=return_location,
        pickup_at=pickup_at,
        return_at=return_at,
        category=category,
        min_daily_fils=min_daily_fils,
        max_daily_fils=max_daily_fils,
        seats=seats,
        transmission=transmission,
        vendor=vendor,
        q=q,
        sort=sort,
        page=page,
        page_size=page_size,
    )
    return await service.search(session, settings, params, now=utcnow())


@router.get("/cars/{car_id}", response_model=CarDetail)
async def get_car(car_id: int, session: SessionDep) -> CarDetail:
    car, vendor, location = await service.get_public_car(session, car_id)
    return service.car_detail(car, vendor, location)


@router.get("/cars/{car_id}/availability", response_model=AvailabilityOut)
async def get_availability(
    car_id: int,
    session: SessionDep,
    settings: SettingsDep,
    start: Annotated[date | None, Query()] = None,
    end: Annotated[date | None, Query()] = None,
) -> AvailabilityOut:
    """Busy ranges (bookings incl. cleaning buffer, maintenance) and per-day prices for the
    date picker. Defaults to the next 90 days."""
    first = start or dubai_today()
    last = end or first + timedelta(days=90)
    return await service.availability(session, settings, car_id, first, last)


@router.post("/cars/{car_id}/quote", response_model=QuoteOut)
async def quote(
    car_id: int, body: RentalRequest, session: SessionDep, settings: SettingsDep
) -> QuoteOut:
    """Full price breakdown (rental with weekly/monthly caps, insurance, extras, delivery,
    5% VAT) plus the separate security deposit. Does not reserve the car."""
    *_, out = await service.quote_for_car(session, settings, car_id, body, now=utcnow())
    return out


@router.get("/cars/{car_id}/reviews", response_model=list[ReviewOut])
async def list_reviews(
    car_id: int,
    session: SessionDep,
    limit: Annotated[int, Query(ge=1, le=50)] = 10,
) -> list[ReviewOut]:
    rows = (
        await session.execute(
            select(Review, User.full_name)
            .join(User, User.id == Review.user_id)
            .where(Review.car_id == car_id)
            .order_by(Review.created_at.desc())
            .limit(limit)
        )
    ).all()
    return [
        ReviewOut(
            id=review.id,
            rating=review.rating,
            comment=review.comment,
            author=_initials_name(name),
            created_at=review.created_at,
        )
        for review, name in rows
    ]


def _initials_name(full_name: str) -> str:
    """'Priya Raman' -> 'Priya R.' (reviews never show full surnames)."""
    parts = full_name.split()
    if len(parts) < 2:
        return full_name
    return f"{parts[0]} {parts[-1][0]}."
