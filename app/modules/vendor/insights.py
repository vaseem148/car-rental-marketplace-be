"""Vendor dashboard, analytics, earnings and dynamic-pricing review."""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query
from sqlalchemy import Numeric, cast, func, literal_column, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from app.core.db import SessionDep
from app.core.deps import SettingsDep
from app.core.errors import NotFound
from app.core.timeutil import dubai_midnight, dubai_today, utcnow
from app.modules.admin.service import commission_bps_for_vendor
from app.modules.auth.deps import VendorUser, vendor_id_of
from app.modules.bookings.models import Booking, BookingStatus
from app.modules.bookings.views import fetch_rows, list_item, list_query
from app.modules.catalog.models import Car, CarStatus, Vendor
from app.modules.catalog.schemas import CategoryCode
from app.modules.dynamic_pricing import service as pricing
from app.modules.dynamic_pricing.models import PricingSuggestion
from app.modules.dynamic_pricing.schemas import (
    ForecastOut,
    ForecastPoint,
    RefreshOut,
    SuggestionOut,
)
from app.modules.ledger import service as ledger
from app.modules.ledger.models import LedgerAccount, LedgerEntry, LedgerTransaction
from app.modules.vendor.schemas import (
    AnalyticsOut,
    CategoryStat,
    DashboardOut,
    DashboardStats,
    EarningsOut,
    LedgerLine,
    RevenuePoint,
    TopCar,
    UtilisationPoint,
    VendorProfile,
)

router = APIRouter(prefix="/api/vendor", tags=["vendor: insights"])

REVENUE_STATUSES = (
    BookingStatus.CONFIRMED,
    BookingStatus.PICKED_UP,
    BookingStatus.RETURNED,
    BookingStatus.SETTLED,
)

# Dubai is UTC+4 all year (no DST). A fixed offset also works on servers without tz data.
DUBAI_OFFSET: ColumnElement[Any] = literal_column("INTERVAL '+04:00'")

_VENDOR_UTILISATION_SQL = text(
    """
    WITH days AS (
        SELECT generate_series(CAST(:start AS timestamptz), CAST(:finish AS timestamptz),
                               interval '1 day') AS day_start
    )
    SELECT (days.day_start AT TIME ZONE INTERVAL '+04:00')::date AS day,
           COALESCE(SUM(EXTRACT(EPOCH FROM (
               LEAST(upper(b.period), days.day_start + interval '1 day')
               - GREATEST(lower(b.period), days.day_start)))), 0) / 86400.0 AS car_days
    FROM days
    LEFT JOIN car_blocks b
           ON b.period && tstzrange(days.day_start, days.day_start + interval '1 day')
          AND b.kind = 'booking' AND b.status = 'booked'
          AND b.car_id IN (SELECT id FROM cars WHERE vendor_id = :vendor_id)
    GROUP BY days.day_start
    ORDER BY days.day_start
    """
)

_CATEGORY_DAYS_SQL = text(
    """
    SELECT c.category,
           SUM(EXTRACT(EPOCH FROM (LEAST(upper(b.period), :finish)
                                   - GREATEST(lower(b.period), :start)))) / 86400.0
    FROM car_blocks b JOIN cars c ON c.id = b.car_id
    WHERE c.vendor_id = :vendor_id AND b.kind = 'booking' AND b.status = 'booked'
      AND b.period && tstzrange(:start, :finish)
    GROUP BY c.category
    """
)


def _net_revenue() -> ColumnElement[Any]:
    """Vendor share of the pre-VAT subtotal after the commission snapshot of each booking."""
    return func.coalesce(
        func.sum(
            Booking.subtotal_fils
            - func.round(
                cast(Booking.subtotal_fils, Numeric)
                * func.coalesce(Booking.commission_bps, 0)
                / 10_000
            )
        ),
        0,
    )


async def _active_car_count(session: AsyncSession, vendor_id: uuid.UUID) -> int:
    count = await session.scalar(
        select(func.count()).where(Car.vendor_id == vendor_id, Car.status == CarStatus.ACTIVE)
    )
    return int(count or 0)


async def _utilisation_series(
    session: AsyncSession, vendor_id: uuid.UUID, start: date, end: date, fleet: int
) -> list[UtilisationPoint]:
    rows = await session.execute(
        _VENDOR_UTILISATION_SQL,
        {"start": dubai_midnight(start), "finish": dubai_midnight(end), "vendor_id": vendor_id},
    )
    return [
        UtilisationPoint(
            date=day, bps=round(min(1.0, float(car_days) / fleet) * 10_000) if fleet else 0
        )
        for day, car_days in rows
    ]


@router.get("/dashboard", response_model=DashboardOut)
async def dashboard(user: VendorUser, session: SessionDep, settings: SettingsDep) -> DashboardOut:
    """Today's pickups and returns, deposits to settle and the headline numbers."""
    vendor_id = vendor_id_of(user)
    vendor = await session.get(Vendor, vendor_id)
    if vendor is None:
        raise NotFound("Rental company not found.", code="VENDOR_NOT_FOUND")
    now = utcnow()
    today = dubai_today(now)
    day_start, day_end = dubai_midnight(today), dubai_midnight(today + timedelta(days=1))

    active_cars = await _active_car_count(session, vendor_id)
    pending_cars = await session.scalar(
        select(func.count()).where(Car.vendor_id == vendor_id, Car.status == CarStatus.PENDING)
    )

    async def count_bookings(*conditions: ColumnElement[bool]) -> int:
        value = await session.scalar(
            select(func.count()).where(Booking.vendor_id == vendor_id, *conditions)
        )
        return int(value or 0)

    series = await _utilisation_series(
        session, vendor_id, today - timedelta(days=30), today - timedelta(days=1), active_cars
    )
    revenue = await session.scalar(
        select(_net_revenue()).where(
            Booking.vendor_id == vendor_id,
            Booking.status.in_(REVENUE_STATUSES),
            Booking.pickup_at >= now - timedelta(days=30),
            Booking.pickup_at < now,
        )
    )
    pending_suggestions = await session.scalar(
        select(func.count())
        .select_from(PricingSuggestion)
        .join(Car, Car.id == PricingSuggestion.car_id)
        .where(Car.vendor_id == vendor_id, PricingSuggestion.status == "pending")
    )

    base = list_query().where(Booking.vendor_id == vendor_id)
    pickups = await fetch_rows(
        session,
        base.where(
            Booking.pickup_at >= day_start,
            Booking.pickup_at < day_end,
            Booking.status.in_([BookingStatus.CONFIRMED, BookingStatus.PICKED_UP]),
        ).order_by(Booking.pickup_at),
    )
    returns = await fetch_rows(
        session,
        base.where(
            Booking.return_at >= day_start,
            Booking.return_at < day_end,
            Booking.status.in_([BookingStatus.PICKED_UP, BookingStatus.RETURNED]),
        ).order_by(Booking.return_at),
    )
    to_settle = await fetch_rows(
        session,
        base.where(Booking.status == BookingStatus.RETURNED)
        .order_by(Booking.returned_at)
        .limit(10),
    )
    return DashboardOut(
        vendor=VendorProfile(
            id=vendor.id,
            name=vendor.name,
            slug=vendor.slug,
            status=vendor.status,
            tagline=vendor.tagline,
            brand_color=vendor.brand_color,
            commission_bps=await commission_bps_for_vendor(session, settings, vendor_id),
        ),
        stats=DashboardStats(
            active_cars=active_cars,
            pending_cars=int(pending_cars or 0),
            cars_out_now=await count_bookings(Booking.status == BookingStatus.PICKED_UP),
            utilisation_30d_bps=round(sum(point.bps for point in series) / len(series))
            if series
            else 0,
            revenue_30d_fils=int(revenue or 0),
            earnings_balance_fils=await ledger.vendor_balance(session, vendor_id),
            pending_suggestions=int(pending_suggestions or 0),
            deposits_to_settle=await count_bookings(Booking.status == BookingStatus.RETURNED),
            upcoming_7d=await count_bookings(
                Booking.status == BookingStatus.CONFIRMED,
                Booking.pickup_at >= now,
                Booking.pickup_at < now + timedelta(days=7),
            ),
        ),
        today_pickups=[list_item(row, user.role) for row in pickups],
        today_returns=[list_item(row, user.role) for row in returns],
        to_settle=[list_item(row, user.role) for row in to_settle],
    )


@router.get("/analytics", response_model=AnalyticsOut)
async def analytics(
    user: VendorUser,
    session: SessionDep,
    days: Annotated[int, Query(ge=7, le=365)] = 90,
) -> AnalyticsOut:
    """Utilisation per day, revenue per month, and per-category and per-car performance."""
    vendor_id = vendor_id_of(user)
    now = utcnow()
    today = dubai_today(now)
    start = today - timedelta(days=days)
    fleet = await _active_car_count(session, vendor_id)
    utilisation = await _utilisation_series(
        session, vendor_id, start, today - timedelta(days=1), fleet
    )

    month = func.to_char(func.timezone(DUBAI_OFFSET, Booking.pickup_at), "YYYY-MM")
    revenue_rows = await session.execute(
        select(month, func.sum(Booking.subtotal_fils), _net_revenue(), func.count())
        .where(
            Booking.vendor_id == vendor_id,
            Booking.status.in_(REVENUE_STATUSES),
            Booking.pickup_at >= dubai_midnight(today.replace(day=1)) - timedelta(days=335),
            Booking.pickup_at < now,
        )
        .group_by(month)
        .order_by(month)
    )
    revenue = [
        RevenuePoint(
            month=row[0],
            gross_fils=int(row[1] or 0),
            net_fils=int(row[2] or 0),
            bookings=int(row[3]),
        )
        for row in revenue_rows
    ]

    window_start, window_end = dubai_midnight(start), dubai_midnight(today)
    car_counts = dict(
        (
            await session.execute(
                select(Car.category, func.count())
                .where(Car.vendor_id == vendor_id, Car.status == CarStatus.ACTIVE)
                .group_by(Car.category)
            )
        ).all()
    )
    category_days: dict[str, float] = {
        str(row[0]): float(row[1] or 0)
        for row in await session.execute(
            _CATEGORY_DAYS_SQL,
            {"start": window_start, "finish": window_end, "vendor_id": vendor_id},
        )
    }
    category_revenue = dict(
        (
            await session.execute(
                select(Car.category, _net_revenue())
                .join(Car, Car.id == Booking.car_id)
                .where(
                    Booking.vendor_id == vendor_id,
                    Booking.status.in_(REVENUE_STATUSES),
                    Booking.pickup_at >= window_start,
                    Booking.pickup_at < window_end,
                )
                .group_by(Car.category)
            )
        ).all()
    )
    categories = [
        CategoryStat(
            category=category,
            cars=int(count),
            utilisation_bps=round(
                min(1.0, category_days.get(category, 0.0) / (int(count) * days)) * 10_000
            ),
            revenue_fils=int(category_revenue.get(category, 0) or 0),
        )
        for category, count in sorted(car_counts.items())
    ]

    top_rows = await session.execute(
        select(Car, func.count(Booking.id), _net_revenue())
        .join(Booking, Booking.car_id == Car.id)
        .where(
            Car.vendor_id == vendor_id,
            Booking.status.in_(REVENUE_STATUSES),
            Booking.pickup_at >= window_start,
            Booking.pickup_at < window_end,
        )
        .group_by(Car.id)
        .order_by(_net_revenue().desc())
        .limit(5)
    )
    top_cars = [
        TopCar(
            car_id=car.id,
            title=car.title,
            image=car.images[0] if car.images else None,
            bookings=int(bookings),
            revenue_fils=int(net or 0),
        )
        for car, bookings, net in top_rows
    ]
    return AnalyticsOut(
        utilisation=utilisation, revenue=revenue, categories=categories, top_cars=top_cars
    )


@router.get("/earnings", response_model=EarningsOut)
async def earnings(user: VendorUser, session: SessionDep, settings: SettingsDep) -> EarningsOut:
    """The vendor's ledger account: rentals net of commission, deductions, refunds."""
    vendor_id = vendor_id_of(user)
    totals = dict(
        (
            await session.execute(
                select(LedgerTransaction.kind, func.sum(LedgerEntry.amount_fils))
                .join(LedgerTransaction, LedgerTransaction.id == LedgerEntry.transaction_id)
                .where(
                    LedgerEntry.account == LedgerAccount.VENDOR_PAYABLE,
                    LedgerEntry.vendor_id == vendor_id,
                )
                .group_by(LedgerTransaction.kind)
            )
        ).all()
    )
    commission = await session.scalar(
        select(func.coalesce(func.sum(LedgerEntry.amount_fils), 0))
        .join(LedgerTransaction, LedgerTransaction.id == LedgerEntry.transaction_id)
        .join(Booking, Booking.id == LedgerTransaction.booking_id)
        .where(LedgerEntry.account == LedgerAccount.COMMISSION, Booking.vendor_id == vendor_id)
    )
    lines = (
        await session.execute(
            select(LedgerTransaction, LedgerEntry.amount_fils, Booking.reference)
            .join(LedgerEntry, LedgerEntry.transaction_id == LedgerTransaction.id)
            .outerjoin(Booking, Booking.id == LedgerTransaction.booking_id)
            .where(
                LedgerEntry.account == LedgerAccount.VENDOR_PAYABLE,
                LedgerEntry.vendor_id == vendor_id,
            )
            .order_by(LedgerTransaction.created_at.desc())
            .limit(50)
        )
    ).all()
    return EarningsOut(
        balance_fils=await ledger.vendor_balance(session, vendor_id),
        rentals_fils=-int(totals.get("rental_payment", 0) or 0),
        deductions_fils=-int(totals.get("deposit_deductions", 0) or 0),
        refunds_fils=int(totals.get("cancellation_refund", 0) or 0),
        commission_fils=-int(commission or 0),
        commission_bps=await commission_bps_for_vendor(session, settings, vendor_id),
        lines=[
            LedgerLine(
                created_at=transaction.created_at,
                kind=transaction.kind,
                memo=transaction.memo,
                amount_fils=-int(amount),
                booking_reference=reference,
            )
            for transaction, amount, reference in lines
        ],
    )


@router.get("/pricing/suggestions", response_model=list[SuggestionOut])
async def list_suggestions(
    user: VendorUser,
    session: SessionDep,
    status_filter: Annotated[
        Literal["pending", "accepted", "rejected", "superseded"], Query(alias="status")
    ] = "pending",
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
) -> list[SuggestionOut]:
    rows = (
        await session.execute(
            select(PricingSuggestion, Car)
            .join(Car, Car.id == PricingSuggestion.car_id)
            .where(Car.vendor_id == vendor_id_of(user), PricingSuggestion.status == status_filter)
            .order_by(PricingSuggestion.start_date, Car.id)
            .limit(limit)
        )
    ).all()
    return [_suggestion_out(suggestion, car) for suggestion, car in rows]


def _suggestion_out(suggestion: PricingSuggestion, car: Car) -> SuggestionOut:
    return SuggestionOut(
        id=suggestion.id,
        car_id=car.id,
        car_title=car.title,
        car_image=car.images[0] if car.images else None,
        category=car.category,
        start_date=suggestion.start_date,
        end_date=suggestion.end_date,
        current_rate_fils=suggestion.current_rate_fils,
        suggested_rate_fils=suggestion.suggested_rate_fils,
        change_bps=suggestion.change_bps,
        forecast_utilisation_bps=suggestion.forecast_utilisation_bps,
        reasons=list(suggestion.reasons),
        explanation=suggestion.explanation,
        status=suggestion.status,
        created_at=suggestion.created_at,
        decided_at=suggestion.decided_at,
    )


async def _decided(session: AsyncSession, suggestion: PricingSuggestion) -> SuggestionOut:
    car = await session.get(Car, suggestion.car_id)
    if car is None:  # pragma: no cover
        raise NotFound("Car not found.")
    return _suggestion_out(suggestion, car)


@router.post("/pricing/suggestions/{suggestion_id}/accept", response_model=SuggestionOut)
async def accept_suggestion(
    suggestion_id: uuid.UUID, user: VendorUser, session: SessionDep
) -> SuggestionOut:
    """Applies the suggested rate to every day of the range (new quotes only; existing
    bookings keep their price)."""
    suggestion = await pricing.accept(
        session, suggestion_id, vendor_id=vendor_id_of(user), user_id=user.id, now=utcnow()
    )
    await session.commit()
    return await _decided(session, suggestion)


@router.post("/pricing/suggestions/{suggestion_id}/reject", response_model=SuggestionOut)
async def reject_suggestion(
    suggestion_id: uuid.UUID, user: VendorUser, session: SessionDep
) -> SuggestionOut:
    suggestion = await pricing.reject(
        session, suggestion_id, vendor_id=vendor_id_of(user), user_id=user.id, now=utcnow()
    )
    await session.commit()
    return await _decided(session, suggestion)


@router.post("/pricing/refresh", response_model=RefreshOut)
async def refresh_suggestions(user: VendorUser, session: SessionDep) -> RefreshOut:
    """Re-runs the forecast now (it also runs daily on the job queue)."""
    created = await pricing.refresh_suggestions(
        session, today=dubai_today(), vendor_id=vendor_id_of(user)
    )
    await session.commit()
    return RefreshOut(created=created)


@router.get("/pricing/forecast", response_model=ForecastOut)
async def forecast(
    user: VendorUser,
    session: SessionDep,
    category: CategoryCode,
    days: Annotated[int, Query(ge=7, le=90)] = 60,
) -> ForecastOut:
    """Daily forecast utilisation for a category, with bookings already on the books and the
    same days last year."""
    vendor_id_of(user)
    fleet, points = await pricing.category_forecast(
        session, category, today=dubai_today(), days=days
    )
    return ForecastOut(
        category=category,
        fleet_size=fleet,
        points=[ForecastPoint(**point) for point in points],
    )
