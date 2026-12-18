"""Vendor fleet: cars, the fleet timeline (cars x days) and maintenance blocks."""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from typing import Annotated

from fastapi import APIRouter, Query, Response, status
from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import EXCLUSION_VIOLATION, SessionDep, pg_error_code
from app.core.deps import SettingsDep
from app.core.errors import Conflict, NotFound, Unprocessable
from app.core.money import apply_bps
from app.core.timeutil import dubai_midnight, dubai_today, ensure_aware, utcnow
from app.modules.auth.deps import VendorUser, vendor_id_of
from app.modules.auth.models import User
from app.modules.bookings.models import Booking, BookingStatus
from app.modules.catalog.defaults import (
    CATEGORY_DEFAULTS,
    CEILING_BPS,
    FLOOR_BPS,
    MONTHLY_FACTOR,
    WEEKLY_FACTOR,
)
from app.modules.catalog.models import (
    ACTIVE_BLOCK_STATUSES,
    BlockStatus,
    Car,
    CarBlock,
    CarRateOverride,
    CarStatus,
    Location,
    Vendor,
)
from app.modules.catalog.schemas import DayRateOut
from app.modules.catalog.service import (
    day_rates,
    load_overrides,
    overlaps,
    resolve_location,
    summary_fields,
)
from app.modules.dynamic_pricing.models import PricingSuggestion
from app.modules.vendor.schemas import (
    CarCreateIn,
    CarUpdateIn,
    MaintenanceIn,
    TimelineBlock,
    TimelineCar,
    TimelineOut,
    VendorCarOut,
    check_rate_card,
)

router = APIRouter(prefix="/api/vendor", tags=["vendor: fleet"])


async def _car_for_vendor(
    session: AsyncSession, user: User, car_id: int, *, lock: bool = False
) -> Car:
    stmt = select(Car).where(Car.id == car_id)
    if lock:
        stmt = stmt.with_for_update()
    car = await session.scalar(stmt)
    if car is None or car.vendor_id != vendor_id_of(user):
        raise NotFound("Car not found.", code="CAR_NOT_FOUND")
    return car


async def _vendor_car_out(session: AsyncSession, car: Car) -> VendorCarOut:
    vendor = await session.get(Vendor, car.vendor_id)
    location = await session.get(Location, car.location_id)
    if vendor is None or location is None:  # pragma: no cover - FK guarantees both
        raise NotFound("Car not found.")
    pending = await session.scalar(
        select(func.count()).where(
            PricingSuggestion.car_id == car.id, PricingSuggestion.status == "pending"
        )
    )
    upcoming = await session.scalar(
        select(func.count()).where(
            Booking.car_id == car.id,
            Booking.status.in_([BookingStatus.CONFIRMED, BookingStatus.PENDING]),
            Booking.pickup_at >= utcnow(),
        )
    )
    return VendorCarOut(
        **summary_fields(car, vendor, location),
        weekly_rate_fils=car.weekly_rate_fils,
        monthly_rate_fils=car.monthly_rate_fils,
        included_km_per_day=car.included_km_per_day,
        extra_km_fee_fils=car.extra_km_fee_fils,
        refuel_fee_per_eighth_fils=car.refuel_fee_per_eighth_fils,
        description_en=car.description_en,
        description_ar=car.description_ar,
        status=car.status,
        plate_code=car.plate_code,
        price_floor_fils=car.price_floor_fils,
        price_ceiling_fils=car.price_ceiling_fils,
        odometer_km=car.odometer_km,
        pending_suggestions=int(pending or 0),
        upcoming_bookings=int(upcoming or 0),
        created_at=car.created_at,
    )


@router.get("/cars", response_model=list[VendorCarOut])
async def list_cars(user: VendorUser, session: SessionDep) -> list[VendorCarOut]:
    cars = (
        await session.scalars(
            select(Car).where(Car.vendor_id == vendor_id_of(user)).order_by(Car.category, Car.id)
        )
    ).all()
    return [await _vendor_car_out(session, car) for car in cars]


@router.post("/cars", response_model=VendorCarOut, status_code=status.HTTP_201_CREATED)
async def create_car(body: CarCreateIn, user: VendorUser, session: SessionDep) -> VendorCarOut:
    """New cars start as `pending` until an admin approves them."""
    defaults = CATEGORY_DEFAULTS[body.category]
    location = await resolve_location(session, body.location_code)
    daily = body.daily_rate_fils
    car = Car(
        vendor_id=vendor_id_of(user),
        location_id=location.id,
        make=body.make.strip(),
        model=body.model.strip(),
        year=body.year,
        category=body.category,
        seats=body.seats,
        doors=body.doors,
        transmission=body.transmission,
        fuel=body.fuel,
        color=body.color,
        plate_code=body.plate_code,
        daily_rate_fils=daily,
        weekly_rate_fils=body.weekly_rate_fils or daily * WEEKLY_FACTOR,
        monthly_rate_fils=body.monthly_rate_fils or daily * MONTHLY_FACTOR,
        price_floor_fils=body.price_floor_fils or apply_bps(daily, FLOOR_BPS),
        price_ceiling_fils=body.price_ceiling_fils or apply_bps(daily, CEILING_BPS),
        deposit_fils=body.deposit_fils if body.deposit_fils is not None else defaults.deposit_fils,
        excess_fils=body.excess_fils if body.excess_fils is not None else defaults.excess_fils,
        full_cdw_daily_fils=body.full_cdw_daily_fils
        if body.full_cdw_daily_fils is not None
        else defaults.full_cdw_daily_fils,
        included_km_per_day=body.included_km_per_day
        if body.included_km_per_day is not None
        else 250,
        extra_km_fee_fils=body.extra_km_fee_fils
        if body.extra_km_fee_fils is not None
        else defaults.extra_km_fee_fils,
        refuel_fee_per_eighth_fils=body.refuel_fee_per_eighth_fils
        if body.refuel_fee_per_eighth_fils is not None
        else defaults.refuel_fee_per_eighth_fils,
        min_driver_age=body.min_driver_age or defaults.min_driver_age,
        features=body.features or [],
        images=body.images or [],
        description_en=body.description_en,
        description_ar=body.description_ar,
        status=CarStatus.PENDING,
    )
    session.add(car)
    await session.commit()
    return await _vendor_car_out(session, car)


@router.get("/cars/{car_id}", response_model=VendorCarOut)
async def get_car(car_id: int, user: VendorUser, session: SessionDep) -> VendorCarOut:
    return await _vendor_car_out(session, await _car_for_vendor(session, user, car_id))


@router.patch("/cars/{car_id}", response_model=VendorCarOut)
async def update_car(
    car_id: int, body: CarUpdateIn, user: VendorUser, session: SessionDep
) -> VendorCarOut:
    """Edit details and rates. Changing the base rate supersedes pending price suggestions."""
    car = await _car_for_vendor(session, user, car_id, lock=True)
    changes = body.model_dump(exclude_unset=True, by_alias=False)
    if "status" in changes:
        if car.status in (CarStatus.PENDING, CarStatus.REJECTED):
            raise Conflict("This car is waiting for admin approval.", code="CAR_NOT_APPROVED")
        car.status = changes.pop("status")
    if "location_code" in changes:
        car.location_id = (await resolve_location(session, changes.pop("location_code"))).id

    daily = changes.get("daily_rate_fils") or car.daily_rate_fils
    _check_rate_card_safe(
        daily,
        changes.get("weekly_rate_fils", car.weekly_rate_fils),
        changes.get("monthly_rate_fils", car.monthly_rate_fils),
        changes.get("price_floor_fils", car.price_floor_fils),
        changes.get("price_ceiling_fils", car.price_ceiling_fils),
    )
    if "daily_rate_fils" in changes and changes["daily_rate_fils"] != car.daily_rate_fils:
        await session.execute(
            update(PricingSuggestion)
            .where(PricingSuggestion.car_id == car.id, PricingSuggestion.status == "pending")
            .values(status="superseded")
        )
    for key, value in changes.items():
        if value is not None:
            setattr(car, key, value)
    await session.commit()
    await session.refresh(car)
    return await _vendor_car_out(session, car)


def _check_rate_card_safe(
    daily: int, weekly: int | None, monthly: int | None, floor: int | None, ceiling: int | None
) -> None:
    try:
        check_rate_card(daily, weekly, monthly, floor, ceiling)
    except ValueError as exc:
        raise Unprocessable(str(exc), code="INVALID_RATES") from exc


@router.get("/cars/{car_id}/rates", response_model=list[DayRateOut])
async def car_rates(
    car_id: int,
    user: VendorUser,
    session: SessionDep,
    start: Annotated[date | None, Query()] = None,
    days: Annotated[int, Query(ge=1, le=120)] = 60,
) -> list[DayRateOut]:
    """Effective daily rate per day (base rate or an accepted dynamic-pricing override)."""
    car = await _car_for_vendor(session, user, car_id)
    first = start or dubai_today()
    dates = [first + timedelta(days=offset) for offset in range(days)]
    overrides = (await load_overrides(session, [car.id], dates[0], dates[-1])).get(car.id, {})
    return day_rates(car, dates, overrides)


@router.delete("/cars/{car_id}/rates", status_code=status.HTTP_204_NO_CONTENT)
async def reset_rates(
    car_id: int,
    user: VendorUser,
    session: SessionDep,
    start: Annotated[date, Query()],
    end: Annotated[date, Query()],
) -> Response:
    """Removes dynamic overrides in a date range (back to the base rate)."""
    car = await _car_for_vendor(session, user, car_id)
    await session.execute(
        delete(CarRateOverride).where(
            CarRateOverride.car_id == car.id,
            CarRateOverride.day >= start,
            CarRateOverride.day <= end,
        )
    )
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/timeline", response_model=TimelineOut)
async def timeline(
    user: VendorUser,
    session: SessionDep,
    settings: SettingsDep,
    start: Annotated[date | None, Query()] = None,
    days: Annotated[int, Query(ge=1, le=62)] = 14,
) -> TimelineOut:
    """Every car of the fleet against the next N days: holds, bookings (with the cleaning
    buffer) and maintenance windows."""
    vendor_id = vendor_id_of(user)
    first = start or dubai_today()
    last = first + timedelta(days=days - 1)
    range_start, range_end = dubai_midnight(first), dubai_midnight(last + timedelta(days=1))
    cars = (
        await session.scalars(
            select(Car)
            .where(Car.vendor_id == vendor_id, Car.status != CarStatus.REJECTED)
            .order_by(Car.category, Car.id)
        )
    ).all()
    rows = (
        await session.execute(
            select(CarBlock, Booking.reference, Booking.status, User.full_name)
            .outerjoin(Booking, Booking.id == CarBlock.booking_id)
            .outerjoin(User, User.id == Booking.customer_id)
            .where(
                CarBlock.car_id.in_([car.id for car in cars]),
                CarBlock.status.in_(ACTIVE_BLOCK_STATUSES),
                overlaps(range_start, range_end),
            )
            .order_by(CarBlock.period)
        )
    ).all()
    by_car: dict[int, list[TimelineBlock]] = {car.id: [] for car in cars}
    for block, reference, booking_status, customer_name in rows:
        lower, upper = block.period.lower, block.period.upper
        if lower is None or upper is None:
            continue
        by_car[block.car_id].append(
            TimelineBlock(
                id=block.id,
                kind=block.kind,
                status=block.status,
                start=lower,
                end=upper,
                booking_id=block.booking_id,
                reference=reference,
                customer_name=customer_name,
                booking_status=booking_status,
                note=block.note,
            )
        )
    return TimelineOut(
        start_date=first,
        end_date=last,
        cleaning_buffer_minutes=settings.cleaning_buffer_minutes,
        cars=[
            TimelineCar(
                id=car.id,
                title=car.title,
                plate_code=car.plate_code,
                category=car.category,
                image=car.images[0] if car.images else None,
                status=car.status,
                blocks=by_car[car.id],
            )
            for car in cars
        ],
    )


@router.post(
    "/cars/{car_id}/maintenance",
    response_model=TimelineBlock,
    status_code=status.HTTP_201_CREATED,
    responses={409: {"description": "`CAR_UNAVAILABLE`: overlaps a booking or other block"}},
)
async def add_maintenance(
    car_id: int, body: MaintenanceIn, user: VendorUser, session: SessionDep
) -> TimelineBlock:
    """Blocks the car for servicing. Uses the same exclusion constraint as bookings, so it can
    never overlap a rental."""
    car = await _car_for_vendor(session, user, car_id)
    start, end = ensure_aware(body.start), ensure_aware(body.end)
    if end <= start:
        raise Unprocessable("The end must be after the start.", code="INVALID_DATES")
    if end - start > timedelta(days=60):
        raise Unprocessable("Maintenance blocks are limited to 60 days.", code="BLOCK_TOO_LONG")
    block = CarBlock(
        created_at=utcnow(),
        car_id=car.id,
        kind="maintenance",
        period=Range(start, end, bounds="[)"),
        status=BlockStatus.MAINTENANCE,
        note=body.note.strip(),
        created_by=user.id,
    )
    session.add(block)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        if pg_error_code(exc) == EXCLUSION_VIOLATION:
            raise Conflict(
                "The car is booked during part of that time.",
                code="CAR_UNAVAILABLE",
                details={"guard": "exclusion_constraint"},
            ) from exc
        raise
    return TimelineBlock(
        id=block.id,
        kind=block.kind,
        status=block.status,
        start=start,
        end=end,
        booking_id=None,
        reference=None,
        customer_name=None,
        booking_status=None,
        note=block.note,
    )


@router.delete("/maintenance/{block_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_maintenance(
    block_id: uuid.UUID, user: VendorUser, session: SessionDep
) -> Response:
    block = await session.get(CarBlock, block_id)
    if block is None or block.kind != "maintenance":
        raise NotFound("Maintenance block not found.", code="BLOCK_NOT_FOUND")
    await _car_for_vendor(session, user, block.car_id)
    block.status = BlockStatus.RELEASED
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
