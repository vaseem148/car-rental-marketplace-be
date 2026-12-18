"""Dynamic pricing: forecast utilisation per category and day, suggest daily rates inside each
vendor's guardrails, explain every suggestion, and apply only what the vendor accepts."""

from __future__ import annotations

import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from statistics import fmean
from typing import Any

import structlog
from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import jobs
from app.core.errors import Conflict, NotFound
from app.core.timeutil import dubai_midnight, dubai_today
from app.ml.demand import (
    MIN_CHANGE_BPS,
    DemandModel,
    EventWindow,
    events_on,
    explain,
    season_label,
    suggest_rate,
)
from app.modules.catalog.models import Car, CarRateOverride, CarStatus, Vendor, VendorStatus
from app.modules.dynamic_pricing.models import MarketEvent, PricingSuggestion

log = structlog.get_logger(__name__)

HORIZON_DAYS = 60
HISTORY_DAYS = 548  # ~18 months

_UTILISATION_SQL = text(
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
          AND b.car_id IN (SELECT id FROM cars WHERE category = :category)
    GROUP BY days.day_start
    ORDER BY days.day_start
    """
)


async def load_events(session: AsyncSession, start: date, end: date) -> list[EventWindow]:
    rows = (
        await session.scalars(
            select(MarketEvent)
            .where(MarketEvent.ends_on >= start, MarketEvent.starts_on <= end)
            .order_by(MarketEvent.starts_on)
        )
    ).all()
    return [
        EventWindow(
            name=row.name_en,
            starts_on=row.starts_on,
            ends_on=row.ends_on,
            uplift_bps=row.uplift_bps,
            categories=tuple(row.categories) if row.categories else None,
        )
        for row in rows
    ]


async def fleet_sizes(session: AsyncSession) -> dict[str, int]:
    rows = await session.execute(
        select(Car.category, func.count())
        .join(Vendor, Vendor.id == Car.vendor_id)
        .where(Car.status == CarStatus.ACTIVE, Vendor.status == VendorStatus.APPROVED)
        .group_by(Car.category)
    )
    return {category: int(count) for category, count in rows}


async def category_utilisation(
    session: AsyncSession, category: str, start: date, end: date, fleet: int
) -> dict[date, float]:
    """Share of the category's fleet that was (or is already) booked on each day."""
    if fleet <= 0 or end < start:
        return {}
    rows = await session.execute(
        _UTILISATION_SQL,
        {"start": dubai_midnight(start), "finish": dubai_midnight(end), "category": category},
    )
    return {day: min(1.0, float(car_days) / fleet) for day, car_days in rows}


@dataclass
class Segment:
    days: list[date]
    events: list[EventWindow]
    forecasts: list[float] = field(default_factory=list)

    @property
    def event_names(self) -> tuple[str, ...]:
        return tuple(event.name for event in self.events)


def segment_horizon(days: list[date], category: str, events: list[EventWindow]) -> list[Segment]:
    """Event stretches become their own segments; other days are grouped by ISO week, so
    suggestions read like 'GITEX week' or 'week of 5 Jan' instead of noisy single days."""
    segments: list[Segment] = []
    previous_key: tuple[Any, ...] | None = None
    for day in days:
        active = events_on(day, category, events)
        names = tuple(sorted(event.name for event in active))
        key = (names,) if names else ("week", day.isocalendar()[:2])
        if segments and key == previous_key:
            segments[-1].days.append(day)
        else:
            segments.append(Segment(days=[day], events=active))
        previous_key = key
    return segments


@dataclass(frozen=True)
class CategoryForecast:
    model: DemandModel
    on_books: dict[date, float]


async def build_forecasts(
    session: AsyncSession, categories: set[str], events: list[EventWindow], today: date
) -> dict[str, CategoryForecast]:
    fleet = await fleet_sizes(session)
    result: dict[str, CategoryForecast] = {}
    for category in categories:
        size = fleet.get(category, 0)
        history = await category_utilisation(
            session, category, today - timedelta(days=HISTORY_DAYS), today - timedelta(days=1), size
        )
        on_books = await category_utilisation(
            session, category, today, today + timedelta(days=HORIZON_DAYS), size
        )
        model = DemandModel.fit(history, category=category, events=events, as_of=today)
        result[category] = CategoryForecast(model=model, on_books=on_books)
    return result


async def refresh_suggestions(
    session: AsyncSession, *, today: date, vendor_id: uuid.UUID | None = None
) -> int:
    """Replaces pending suggestions for the next HORIZON_DAYS. Returns how many were created."""
    stmt = (
        select(Car)
        .join(Vendor, Vendor.id == Car.vendor_id)
        .where(Car.status == CarStatus.ACTIVE, Vendor.status == VendorStatus.APPROVED)
    )
    if vendor_id is not None:
        stmt = stmt.where(Car.vendor_id == vendor_id)
    cars = list((await session.scalars(stmt.order_by(Car.id))).all())
    if not cars:
        return 0
    horizon = [today + timedelta(days=offset) for offset in range(1, HORIZON_DAYS + 1)]
    events = await load_events(session, today - timedelta(days=HISTORY_DAYS), horizon[-1])
    forecasts = await build_forecasts(session, {car.category for car in cars}, events, today)

    await session.execute(
        update(PricingSuggestion)
        .where(
            PricingSuggestion.car_id.in_([car.id for car in cars]),
            PricingSuggestion.status == "pending",
        )
        .values(status="superseded")
    )

    created = 0
    for car in cars:
        forecast = forecasts[car.category]
        for segment in segment_horizon(horizon, car.category, events):
            segment.forecasts = [
                forecast.model.forecast(
                    day,
                    category=car.category,
                    events=events,
                    on_books=forecast.on_books.get(day, 0.0),
                )
                for day in segment.days
            ]
            utilisation = fmean(segment.forecasts)
            suggestion = suggest_rate(
                car.daily_rate_fils,
                forecast_utilisation=utilisation,
                floor_fils=car.price_floor_fils,
                ceiling_fils=car.price_ceiling_fils,
            )
            if abs(suggestion.change_bps) < MIN_CHANGE_BPS:
                continue
            month = segment.days[0].month
            reasons: list[dict[str, Any]] = [
                {"type": "event", "name": event.name, "upliftBps": event.uplift_bps}
                for event in segment.events
            ]
            if not segment.events and (label := season_label(month)):
                reasons.append({"type": "season", "label": label})
            reasons.append({"type": "utilisation", "forecastBps": round(utilisation * 10_000)})
            guardrail = None
            if suggestion.capped:
                guardrail = (
                    car.price_ceiling_fils
                    if suggestion.capped == "ceiling"
                    else car.price_floor_fils
                )
                reasons.append({"type": "guardrail", "bound": suggestion.capped, "fils": guardrail})
            session.add(
                PricingSuggestion(
                    car_id=car.id,
                    start_date=segment.days[0],
                    end_date=segment.days[-1],
                    current_rate_fils=car.daily_rate_fils,
                    suggested_rate_fils=suggestion.rate_fils,
                    change_bps=suggestion.change_bps,
                    forecast_utilisation_bps=round(utilisation * 10_000),
                    reasons=reasons,
                    explanation=explain(
                        change_bps=suggestion.change_bps,
                        forecast_utilisation=utilisation,
                        event_names=segment.event_names,
                        month=month,
                        capped=suggestion.capped,
                        guardrail_fils=guardrail,
                    )[:255],
                )
            )
            created += 1
    await session.flush()
    return created


@jobs.job_handler("refresh_pricing", every_seconds=86_400)
async def refresh_pricing_job(ctx: jobs.JobContext, _: dict[str, Any]) -> None:
    created = await refresh_suggestions(ctx.session, today=dubai_today(ctx.now))
    log.info("pricing_refreshed", suggestions=created)


async def _suggestion_for_vendor(
    session: AsyncSession, suggestion_id: uuid.UUID, vendor_id: uuid.UUID
) -> tuple[PricingSuggestion, Car]:
    row = (
        await session.execute(
            select(PricingSuggestion, Car)
            .join(Car, Car.id == PricingSuggestion.car_id)
            .where(PricingSuggestion.id == suggestion_id)
            .with_for_update(of=PricingSuggestion)
        )
    ).first()
    if row is None or row[1].vendor_id != vendor_id:
        raise NotFound("Suggestion not found.", code="SUGGESTION_NOT_FOUND")
    if row[0].status != "pending":
        raise Conflict("This suggestion was already decided.", code="ALREADY_DECIDED")
    return row[0], row[1]


async def accept(
    session: AsyncSession,
    suggestion_id: uuid.UUID,
    *,
    vendor_id: uuid.UUID,
    user_id: uuid.UUID,
    now: datetime,
) -> PricingSuggestion:
    suggestion, car = await _suggestion_for_vendor(session, suggestion_id, vendor_id)
    if car.daily_rate_fils != suggestion.current_rate_fils:
        suggestion.status = "superseded"
        raise Conflict(
            "The base rate changed since this suggestion. Refresh suggestions.",
            code="SUGGESTION_STALE",
        )
    days = (suggestion.end_date - suggestion.start_date).days + 1
    rows = [
        {
            "car_id": car.id,
            "day": suggestion.start_date + timedelta(days=offset),
            "daily_rate_fils": suggestion.suggested_rate_fils,
            "source": "dynamic",
            "suggestion_id": suggestion.id,
        }
        for offset in range(days)
    ]
    stmt = insert(CarRateOverride).values(rows)
    await session.execute(
        stmt.on_conflict_do_update(
            index_elements=[CarRateOverride.car_id, CarRateOverride.day],
            set_={
                "daily_rate_fils": stmt.excluded.daily_rate_fils,
                "source": stmt.excluded.source,
                "suggestion_id": stmt.excluded.suggestion_id,
            },
        )
    )
    suggestion.status = "accepted"
    suggestion.decided_at = now
    suggestion.decided_by = user_id
    return suggestion


async def reject(
    session: AsyncSession,
    suggestion_id: uuid.UUID,
    *,
    vendor_id: uuid.UUID,
    user_id: uuid.UUID,
    now: datetime,
) -> PricingSuggestion:
    suggestion, _ = await _suggestion_for_vendor(session, suggestion_id, vendor_id)
    suggestion.status = "rejected"
    suggestion.decided_at = now
    suggestion.decided_by = user_id
    return suggestion


async def category_forecast(
    session: AsyncSession, category: str, *, today: date, days: int
) -> tuple[int, list[dict[str, Any]]]:
    """Daily forecast points for the vendor chart: forecast, already booked, last year."""
    fleet = (await fleet_sizes(session)).get(category, 0)
    horizon = [today + timedelta(days=offset) for offset in range(days)]
    events = await load_events(session, today - timedelta(days=HISTORY_DAYS), horizon[-1])
    forecasts = await build_forecasts(session, {category}, events, today)
    forecast = forecasts[category]
    last_year = await category_utilisation(
        session,
        category,
        horizon[0] - timedelta(days=364),
        horizon[-1] - timedelta(days=364),
        fleet,
    )
    by_day: dict[date, list[str]] = defaultdict(list)
    for day in horizon:
        by_day[day] = [event.name for event in events_on(day, category, events)]
    points = []
    for day in horizon:
        on_books = forecast.on_books.get(day, 0.0)
        points.append(
            {
                "date": day,
                "forecast_bps": round(
                    forecast.model.forecast(
                        day, category=category, events=events, on_books=on_books
                    )
                    * 10_000
                ),
                "on_books_bps": round(on_books * 10_000),
                "last_year_bps": round(last_year.get(day - timedelta(days=364), 0.0) * 10_000),
                "events": by_day[day],
            }
        )
    return fleet, points
