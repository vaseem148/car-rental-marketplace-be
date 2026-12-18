"""Fleet search, availability and quotes.

Availability has exactly one source of truth, the `car_blocks` table. Search uses the same
`&&` (overlaps) test the exclusion constraint enforces, so what the customer sees as available
is what the database will accept, minus anything booked a millisecond earlier.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from sqlalchemy import exists, func, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from app.core.config import Settings
from app.core.errors import NotFound, Unprocessable
from app.core.money import VAT_BPS
from app.core.timeutil import DUBAI, dubai_date, dubai_midnight, ensure_aware
from app.modules.bookings.policy import free_cancellation_deadline
from app.modules.catalog.models import (
    ACTIVE_BLOCK_STATUSES,
    Car,
    CarBlock,
    CarRateOverride,
    CarStatus,
    Category,
    Location,
    Vendor,
    VendorStatus,
)
from app.modules.catalog.schemas import (
    AvailabilityOut,
    BusyRange,
    CarDetail,
    CarSummary,
    CategoryFacet,
    CategoryMeta,
    DayRateOut,
    ExtraOut,
    LocationOut,
    MetaOut,
    PriceSummary,
    QuoteLineOut,
    QuoteOut,
    RentalRequest,
    SearchOut,
    SortCode,
    VendorPublic,
)
from app.modules.pricing.engine import (
    EXTRAS,
    Quote,
    QuoteInput,
    build_quote,
    haversine_km,
    rental_days,
    transfer_fee_fils,
)

BUSINESS_DAY = (time(8, 0), time(22, 0))  # a date is "fully booked" if this window is taken


@dataclass(frozen=True)
class RentalWindow:
    pickup_at: datetime
    return_at: datetime
    days: int

    @property
    def dates(self) -> list[date]:
        return [dubai_date(self.pickup_at + timedelta(days=i)) for i in range(self.days)]

    def block_end(self, settings: Settings) -> datetime:
        """Bookings occupy the car until return + cleaning buffer."""
        return self.return_at + timedelta(minutes=settings.cleaning_buffer_minutes)


def make_window(
    pickup_at: datetime,
    return_at: datetime,
    settings: Settings,
    *,
    now: datetime,
    enforce_lead_time: bool = True,
) -> RentalWindow:
    start = ensure_aware(pickup_at).astimezone(UTC).replace(second=0, microsecond=0)
    end = ensure_aware(return_at).astimezone(UTC).replace(second=0, microsecond=0)
    if end <= start:
        raise Unprocessable("Return must be after pickup.", code="INVALID_DATES")
    if enforce_lead_time and start < now + timedelta(minutes=settings.min_lead_minutes):
        raise Unprocessable(
            f"Pickup must be at least {settings.min_lead_minutes} minutes from now.",
            code="PICKUP_TOO_SOON",
        )
    days = rental_days(start, end)
    if days > settings.max_rental_days:
        raise Unprocessable(
            f"Rentals are limited to {settings.max_rental_days} days.", code="RENTAL_TOO_LONG"
        )
    return RentalWindow(start, end, days)


def overlaps(start: datetime, end: datetime) -> ColumnElement[bool]:
    """`period && tstzrange(start, end, '[)')`: the operator the exclusion constraint uses."""
    return CarBlock.period.op("&&")(func.tstzrange(start, end, literal("[)")))


def blocking(car_id_column: Any, start: datetime, end: datetime) -> ColumnElement[bool]:
    return exists().where(
        CarBlock.car_id == car_id_column,
        CarBlock.status.in_(ACTIVE_BLOCK_STATUSES),
        overlaps(start, end),
    )


async def is_available(
    session: AsyncSession, car_id: int, window: RentalWindow, settings: Settings
) -> bool:
    busy = await session.scalar(
        select(blocking(car_id, window.pickup_at, window.block_end(settings)))
    )
    return not busy


# ---------------------------------------------------------------- serialisation helpers


def location_out(location: Location) -> LocationOut:
    return LocationOut(
        id=location.id,
        code=location.code,
        name_en=location.name_en,
        name_ar=location.name_ar,
        kind=location.kind,
        emirate=location.emirate,
        lat=float(location.lat),
        lng=float(location.lng),
    )


def vendor_public(vendor: Vendor) -> VendorPublic:
    return VendorPublic(
        id=vendor.id,
        name=vendor.name,
        slug=vendor.slug,
        tagline=vendor.tagline,
        brand_color=vendor.brand_color,
    )


def summary_fields(car: Car, vendor: Vendor, location: Location) -> dict[str, Any]:
    return {
        "id": car.id,
        "make": car.make,
        "model": car.model,
        "year": car.year,
        "title": car.title,
        "category": car.category,
        "seats": car.seats,
        "doors": car.doors,
        "transmission": car.transmission,
        "fuel": car.fuel,
        "color": car.color,
        "images": list(car.images),
        "photo_is_representative": car.photo_is_representative,
        "features": list(car.features),
        "daily_rate_fils": car.daily_rate_fils,
        "deposit_fils": car.deposit_fils,
        "excess_fils": car.excess_fils,
        "full_cdw_daily_fils": car.full_cdw_daily_fils,
        "min_driver_age": car.min_driver_age,
        "rating_avg": float(car.rating_avg) if car.rating_avg is not None else None,
        "review_count": car.review_count,
        "location": location_out(location),
        "vendor": vendor_public(vendor),
    }


def car_summary(
    car: Car, vendor: Vendor, location: Location, price: PriceSummary | None = None
) -> CarSummary:
    return CarSummary(**summary_fields(car, vendor, location), price=price)


def car_detail(
    car: Car, vendor: Vendor, location: Location, price: PriceSummary | None = None
) -> CarDetail:
    return CarDetail(
        **summary_fields(car, vendor, location),
        price=price,
        weekly_rate_fils=car.weekly_rate_fils,
        monthly_rate_fils=car.monthly_rate_fils,
        included_km_per_day=car.included_km_per_day,
        extra_km_fee_fils=car.extra_km_fee_fils,
        refuel_fee_per_eighth_fils=car.refuel_fee_per_eighth_fils,
        description_en=car.description_en,
        description_ar=car.description_ar,
    )


# ---------------------------------------------------------------- reference data


async def locations_by_code(session: AsyncSession) -> dict[str, Location]:
    rows = (await session.scalars(select(Location).order_by(Location.id))).all()
    return {location.code: location for location in rows}


async def resolve_location(session: AsyncSession, code: str) -> Location:
    location = await session.scalar(select(Location).where(Location.code == code.upper()))
    if location is None:
        raise Unprocessable(f"Unknown location {code!r}.", code="UNKNOWN_LOCATION")
    return location


async def meta(session: AsyncSession, settings: Settings) -> MetaOut:
    locations = (await session.scalars(select(Location).order_by(Location.id))).all()
    stats = (
        await session.execute(
            select(
                Car.category,
                func.count(),
                func.min(Car.daily_rate_fils),
                func.min(Car.min_driver_age),
            )
            .join(Vendor, Vendor.id == Car.vendor_id)
            .where(Car.status == CarStatus.ACTIVE, Vendor.status == VendorStatus.APPROVED)
            .group_by(Car.category)
        )
    ).all()
    by_category = {row[0]: row for row in stats}
    categories = []
    for category in Category:
        row = by_category.get(category.value)
        categories.append(
            CategoryMeta(
                code=category.value,
                count=row[1] if row else 0,
                from_daily_fils=row[2] if row else None,
                min_driver_age=row[3] if row else (25 if category in {"luxury", "sports"} else 21),
            )
        )
    return MetaOut(
        locations=[location_out(location) for location in locations],
        categories=categories,
        extras=[
            ExtraOut(
                code=option.code,
                per_day_fils=option.per_day_fils,
                cap_fils=option.cap_fils,
                max_quantity=option.max_quantity,
            )
            for option in EXTRAS.values()
        ],
        vat_bps=VAT_BPS,
        hold_minutes=settings.hold_minutes,
        cleaning_buffer_minutes=settings.cleaning_buffer_minutes,
        free_cancellation_hours=settings.free_cancellation_hours,
        deposit_release_days=settings.deposit_release_days,
        min_lead_minutes=settings.min_lead_minutes,
        max_rental_days=settings.max_rental_days,
    )


# ---------------------------------------------------------------- rates and quotes


async def load_overrides(
    session: AsyncSession, car_ids: Iterable[int], start: date, end: date
) -> dict[int, dict[date, int]]:
    ids = list(car_ids)
    if not ids:
        return {}
    rows = await session.execute(
        select(CarRateOverride.car_id, CarRateOverride.day, CarRateOverride.daily_rate_fils).where(
            CarRateOverride.car_id.in_(ids),
            CarRateOverride.day >= start,
            CarRateOverride.day <= end,
        )
    )
    result: dict[int, dict[date, int]] = defaultdict(dict)
    for car_id, day, rate in rows:
        result[car_id][day] = rate
    return result


def day_rates(car: Car, dates: Sequence[date], overrides: dict[date, int]) -> list[DayRateOut]:
    return [
        DayRateOut(
            date=day,
            rate_fils=overrides.get(day, car.daily_rate_fils),
            dynamic=day in overrides and overrides[day] != car.daily_rate_fils,
        )
        for day in dates
    ]


def transfer_fees(car_home: Location, pickup: Location, dropoff: Location) -> tuple[int, int]:
    def fee(target: Location) -> int:
        if target.id == car_home.id:
            return 0
        distance = haversine_km(
            float(car_home.lat), float(car_home.lng), float(target.lat), float(target.lng)
        )
        return transfer_fee_fils(distance)

    return fee(pickup), fee(dropoff)


def price_car(
    car: Car,
    window: RentalWindow,
    overrides: dict[date, int],
    *,
    insurance_plan: str = "standard",
    extras: Sequence[tuple[str, int]] = (),
    delivery_fils: int = 0,
    collection_fils: int = 0,
) -> tuple[Quote, list[DayRateOut]]:
    rates = day_rates(car, window.dates, overrides)
    try:
        quote = build_quote(
            QuoteInput(
                day_rates=[rate.rate_fils for rate in rates],
                weekly_fils=car.weekly_rate_fils,
                monthly_fils=car.monthly_rate_fils,
                insurance_plan="full" if insurance_plan == "full" else "standard",
                full_cdw_daily_fils=car.full_cdw_daily_fils,
                excess_fils=car.excess_fils,
                deposit_fils=car.deposit_fils,
                included_km_per_day=car.included_km_per_day,
                extra_km_fee_fils=car.extra_km_fee_fils,
                extras=list(extras),
                delivery_fils=delivery_fils,
                collection_fils=collection_fils,
            )
        )
    except ValueError as exc:
        raise Unprocessable(str(exc), code="INVALID_QUOTE") from exc
    return quote, rates


def quote_out(
    car: Car,
    window: RentalWindow,
    quote: Quote,
    rates: list[DayRateOut],
    *,
    pickup: Location,
    dropoff: Location,
    insurance_plan: str,
    available: bool,
    settings: Settings,
) -> QuoteOut:
    return QuoteOut(
        car_id=car.id,
        available=available,
        unavailable_reason=None if available else "This car is already booked for those dates.",
        pickup_at=window.pickup_at,
        return_at=window.return_at,
        pickup_location=location_out(pickup),
        return_location=location_out(dropoff),
        insurance_plan=insurance_plan,
        rental_days=quote.rental_days,
        day_rates=rates,
        list_price_fils=quote.list_price_fils,
        base_fils=quote.base_fils,
        savings_fils=quote.savings_fils,
        tier=quote.tier,
        lines=[
            QuoteLineOut(
                code=line.code,
                quantity=line.quantity,
                unit_fils=line.unit_fils,
                amount_fils=line.amount_fils,
            )
            for line in quote.lines
        ],
        subtotal_fils=quote.subtotal_fils,
        vat_fils=quote.vat_fils,
        total_fils=quote.total_fils,
        average_daily_fils=quote.average_daily_fils,
        deposit_fils=quote.deposit_fils,
        excess_fils=quote.excess_fils,
        included_km=quote.included_km,
        extra_km_fee_fils=quote.extra_km_fee_fils,
        free_cancellation_until=free_cancellation_deadline(
            window.pickup_at, settings.free_cancellation_hours
        ),
    )


async def get_public_car(session: AsyncSession, car_id: int) -> tuple[Car, Vendor, Location]:
    row = (
        await session.execute(
            select(Car, Vendor, Location)
            .join(Vendor, Vendor.id == Car.vendor_id)
            .join(Location, Location.id == Car.location_id)
            .where(Car.id == car_id)
        )
    ).first()
    if row is None or row[0].status != CarStatus.ACTIVE or row[1].status != VendorStatus.APPROVED:
        raise NotFound("This car is not available on Sayyara.", code="CAR_NOT_FOUND")
    return row[0], row[1], row[2]


async def quote_for_car(
    session: AsyncSession, settings: Settings, car_id: int, request: RentalRequest, *, now: datetime
) -> tuple[Car, Vendor, RentalWindow, Quote, QuoteOut]:
    car, vendor, home = await get_public_car(session, car_id)
    window = make_window(request.pickup_at, request.return_at, settings, now=now)
    pickup = await resolve_location(session, request.pickup_location)
    dropoff = (
        await resolve_location(session, request.return_location)
        if request.return_location
        else pickup
    )
    delivery, collection = transfer_fees(home, pickup, dropoff)
    dates = window.dates
    overrides = (await load_overrides(session, [car.id], dates[0], dates[-1])).get(car.id, {})
    quote, rates = price_car(
        car,
        window,
        overrides,
        insurance_plan=request.insurance_plan,
        extras=[(extra.code, extra.quantity) for extra in request.extras],
        delivery_fils=delivery,
        collection_fils=collection,
    )
    available = await is_available(session, car.id, window, settings)
    out = quote_out(
        car,
        window,
        quote,
        rates,
        pickup=pickup,
        dropoff=dropoff,
        insurance_plan=request.insurance_plan,
        available=available,
        settings=settings,
    )
    return car, vendor, window, quote, out


# ---------------------------------------------------------------- search


@dataclass(frozen=True)
class SearchParams:
    pickup_location: str | None = None
    return_location: str | None = None
    pickup_at: datetime | None = None
    return_at: datetime | None = None
    category: str | None = None
    min_daily_fils: int | None = None
    max_daily_fils: int | None = None
    seats: int | None = None
    transmission: str | None = None
    vendor: str | None = None
    q: str | None = None
    sort: SortCode = "recommended"
    page: int = 1
    page_size: int = 12


async def search(
    session: AsyncSession, settings: Settings, params: SearchParams, *, now: datetime
) -> SearchOut:
    window: RentalWindow | None = None
    if params.pickup_at and params.return_at:
        window = make_window(params.pickup_at, params.return_at, settings, now=now)
    elif params.pickup_at or params.return_at:
        raise Unprocessable("Send both pickupAt and returnAt.", code="INVALID_DATES")

    locations = await locations_by_code(session)
    pickup = locations.get(params.pickup_location.upper()) if params.pickup_location else None
    if params.pickup_location and pickup is None:
        raise Unprocessable("Unknown pickup location.", code="UNKNOWN_LOCATION")
    dropoff = locations.get(params.return_location.upper()) if params.return_location else pickup
    if params.return_location and dropoff is None:
        raise Unprocessable("Unknown return location.", code="UNKNOWN_LOCATION")

    stmt = (
        select(Car, Vendor, Location)
        .join(Vendor, Vendor.id == Car.vendor_id)
        .join(Location, Location.id == Car.location_id)
        .where(Car.status == CarStatus.ACTIVE, Vendor.status == VendorStatus.APPROVED)
    )
    if params.seats:
        stmt = stmt.where(Car.seats >= params.seats)
    if params.transmission:
        stmt = stmt.where(Car.transmission == params.transmission)
    if params.vendor:
        stmt = stmt.where(Vendor.slug == params.vendor)
    if params.q:
        term = f"%{params.q.strip()}%"
        stmt = stmt.where(
            or_(
                Car.make.ilike(term),
                Car.model.ilike(term),
                (Car.make + " " + Car.model).ilike(term),
            )
        )
    if window:
        stmt = stmt.where(~blocking(Car.id, window.pickup_at, window.block_end(settings)))
    rows = (await session.execute(stmt.limit(1000))).all()

    overrides: dict[int, dict[date, int]] = {}
    if window:
        dates = window.dates
        overrides = await load_overrides(session, [row[0].id for row in rows], dates[0], dates[-1])

    priced: list[tuple[CarSummary, int]] = []
    for car, vendor, home in rows:
        price: PriceSummary | None = None
        effective_daily = car.daily_rate_fils
        if window:
            delivery, collection = (0, 0)
            if pickup and dropoff:
                delivery, collection = transfer_fees(home, pickup, dropoff)
            quote, rates = price_car(
                car,
                window,
                overrides.get(car.id, {}),
                delivery_fils=delivery,
                collection_fils=collection,
            )
            effective_daily = -(-quote.base_fils // quote.rental_days)
            price = PriceSummary(
                rental_days=quote.rental_days,
                base_fils=quote.base_fils,
                average_daily_fils=effective_daily,
                delivery_fils=delivery,
                collection_fils=collection,
                total_fils=quote.total_fils,
                savings_fils=quote.savings_fils,
                tier=quote.tier,
                dynamic=any(rate.dynamic for rate in rates),
            )
        if params.min_daily_fils is not None and effective_daily < params.min_daily_fils:
            continue
        if params.max_daily_fils is not None and effective_daily > params.max_daily_fils:
            continue
        priced.append((car_summary(car, vendor, home, price), effective_daily))

    counts: dict[str, int] = defaultdict(int)
    for summary, _ in priced:
        counts[summary.category] += 1
    if params.category:
        priced = [item for item in priced if item[0].category == params.category]

    def recommended_key(item: tuple[CarSummary, int]) -> tuple[int, float, int]:
        summary, daily = item
        at_pickup = 0 if pickup and summary.location.id == pickup.id else 1
        return (at_pickup, -(summary.rating_avg or 0), daily)

    if params.sort == "price_asc":
        priced.sort(key=lambda item: (item[1], item[0].id))
    elif params.sort == "price_desc":
        priced.sort(key=lambda item: (-item[1], item[0].id))
    elif params.sort == "rating":
        priced.sort(key=lambda item: (-(item[0].rating_avg or 0), -item[0].review_count))
    else:
        priced.sort(key=recommended_key)

    start = (params.page - 1) * params.page_size
    return SearchOut(
        items=[summary for summary, _ in priced[start : start + params.page_size]],
        total=len(priced),
        page=params.page,
        page_size=params.page_size,
        category_counts=[
            CategoryFacet(code=category.value, count=counts.get(category.value, 0))
            for category in Category
        ],
        rental_days=window.days if window else None,
    )


# ---------------------------------------------------------------- availability calendar


def _merge(intervals: list[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    merged: list[tuple[datetime, datetime]] = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def classify_dates(
    busy: list[tuple[datetime, datetime]], start: date, end: date
) -> tuple[list[date], list[date]]:
    """Dates whose daytime window is fully covered, and dates with any busy time."""
    merged = _merge(busy)
    full: list[date] = []
    partial: list[date] = []
    day = start
    while day <= end:
        day_start, day_end = dubai_midnight(day), dubai_midnight(day + timedelta(days=1))
        open_start = datetime.combine(day, BUSINESS_DAY[0], tzinfo=DUBAI)
        open_end = datetime.combine(day, BUSINESS_DAY[1], tzinfo=DUBAI)
        touches = any(s < day_end and e > day_start for s, e in merged)
        covered = any(s <= open_start and e >= open_end for s, e in merged)
        if covered:
            full.append(day)
        elif touches:
            partial.append(day)
        day += timedelta(days=1)
    return full, partial


async def availability(
    session: AsyncSession, settings: Settings, car_id: int, start: date, end: date
) -> AvailabilityOut:
    if end < start:
        raise Unprocessable("End date must not be before start date.", code="INVALID_DATES")
    if (end - start).days > 186:
        raise Unprocessable("Ask for at most six months at a time.", code="RANGE_TOO_LONG")
    car, _, _ = await get_public_car(session, car_id)
    range_start, range_end = dubai_midnight(start), dubai_midnight(end + timedelta(days=1))
    blocks = (
        await session.scalars(
            select(CarBlock)
            .where(
                CarBlock.car_id == car_id,
                CarBlock.status.in_(ACTIVE_BLOCK_STATUSES),
                overlaps(range_start, range_end),
            )
            .order_by(CarBlock.period)
        )
    ).all()
    busy: list[BusyRange] = []
    intervals: list[tuple[datetime, datetime]] = []
    for block in blocks:
        lower, upper = block.period.lower, block.period.upper
        if lower is None or upper is None:
            continue
        intervals.append((lower, upper))
        busy.append(BusyRange(start=lower, end=upper, kind=block.kind))
    full, partial = classify_dates(intervals, start, end)
    dates = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    overrides = (await load_overrides(session, [car_id], start, end)).get(car_id, {})
    return AvailabilityOut(
        car_id=car_id,
        start_date=start,
        end_date=end,
        busy=busy,
        fully_booked_dates=full,
        partially_booked_dates=partial,
        day_rates=day_rates(car, dates, overrides),
        cleaning_buffer_minutes=settings.cleaning_buffer_minutes,
    )
