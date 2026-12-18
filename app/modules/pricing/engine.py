"""Pricing engine: pure functions over integer fils, no I/O. Property-tested with Hypothesis.

Rental price uses *capping* (like transit fare capping): every 7 consecutive rental days cost at
most the weekly price and every 30 consecutive days at most the monthly price, so adding a day
can never make a rental cheaper and renting 6 days never costs more than a week.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from app.core.money import div_round_half_up, vat_on

SECONDS_PER_DAY = 86_400
InsurancePlan = Literal["standard", "full"]
RateTier = Literal["daily", "weekly", "monthly"]


@dataclass(frozen=True)
class ExtraOption:
    code: str
    per_day_fils: int
    cap_fils: int  # per unit, per rental
    max_quantity: int


EXTRAS: dict[str, ExtraOption] = {
    "child_seat": ExtraOption("child_seat", per_day_fils=2_500, cap_fils=25_000, max_quantity=2),
    "additional_driver": ExtraOption(
        "additional_driver", per_day_fils=3_000, cap_fils=30_000, max_quantity=2
    ),
    "gps": ExtraOption("gps", per_day_fils=1_500, cap_fils=15_000, max_quantity=1),
}


def rental_days(pickup_at: datetime, return_at: datetime) -> int:
    """Billable days: every started 24-hour period counts, minimum one."""
    delta = return_at - pickup_at
    seconds = delta.days * SECONDS_PER_DAY + delta.seconds
    if seconds <= 0:
        raise ValueError("return must be after pickup")
    return max(1, -(-seconds // SECONDS_PER_DAY))


def _capped(day_rates: Sequence[int], weekly_fils: int, monthly_fils: int) -> tuple[int, RateTier]:
    total = 0
    tier: RateTier = "daily"
    for month_start in range(0, len(day_rates), 30):
        month = day_rates[month_start : month_start + 30]
        weeks_cost = 0
        for week_start in range(0, len(month), 7):
            week_sum = sum(month[week_start : week_start + 7])
            if week_sum > weekly_fils:
                tier = "weekly" if tier == "daily" else tier
            weeks_cost += min(week_sum, weekly_fils)
        if weeks_cost > monthly_fils:
            tier = "monthly"
        total += min(weeks_cost, monthly_fils)
    return total, tier


def base_price(day_rates: Sequence[int], weekly_fils: int, monthly_fils: int) -> int:
    """Sum of daily rates, capped per 7-day block at `weekly_fils` and per 30-day block at
    `monthly_fils`. Non-decreasing in the number of days; never above the plain sum."""
    return _capped(day_rates, weekly_fils, monthly_fils)[0]


def rate_tier(day_rates: Sequence[int], weekly_fils: int, monthly_fils: int) -> RateTier:
    """Which cap shaped the price: `daily` (none), `weekly` or `monthly`."""
    return _capped(day_rates, weekly_fils, monthly_fils)[1]


def extra_price(option: ExtraOption, quantity: int, days: int) -> int:
    return quantity * min(option.per_day_fils * days, option.cap_fils)


def transfer_fee_fils(distance_km: float) -> int:
    """Delivery/collection fee between hubs: AED 2 per km, rounded to AED 5, between AED 35
    and AED 150. Free when the car is already at the requested location."""
    if distance_km < 0.5:
        return 0
    raw = distance_km * 200
    rounded = math.floor(raw / 500 + 0.5) * 500
    return max(3_500, min(rounded, 15_000))


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    radius = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * radius * math.asin(math.sqrt(a))


@dataclass(frozen=True)
class QuoteInput:
    day_rates: list[int]
    weekly_fils: int
    monthly_fils: int
    insurance_plan: InsurancePlan
    full_cdw_daily_fils: int
    excess_fils: int
    deposit_fils: int
    included_km_per_day: int
    extra_km_fee_fils: int
    extras: list[tuple[str, int]] = field(default_factory=list)
    delivery_fils: int = 0
    collection_fils: int = 0


@dataclass(frozen=True)
class QuoteLine:
    code: str
    quantity: int
    unit_fils: int
    amount_fils: int


@dataclass(frozen=True)
class Quote:
    rental_days: int
    day_rates: list[int]
    list_price_fils: int  # plain sum of daily rates
    base_fils: int  # after weekly/monthly caps
    savings_fils: int
    tier: RateTier
    lines: list[QuoteLine]
    subtotal_fils: int
    vat_fils: int
    total_fils: int
    deposit_fils: int
    excess_fils: int
    included_km: int
    extra_km_fee_fils: int

    @property
    def average_daily_fils(self) -> int:
        return div_round_half_up(self.total_fils, self.rental_days)


def build_quote(data: QuoteInput) -> Quote:
    days = len(data.day_rates)
    if days < 1:
        raise ValueError("a rental has at least one day")
    if any(rate <= 0 for rate in data.day_rates):
        raise ValueError("daily rates must be positive")

    list_price = sum(data.day_rates)
    base = base_price(data.day_rates, data.weekly_fils, data.monthly_fils)
    lines = [QuoteLine("rental", days, div_round_half_up(base, days), base)]

    if data.insurance_plan == "full":
        lines.append(
            QuoteLine("full_cdw", days, data.full_cdw_daily_fils, data.full_cdw_daily_fils * days)
        )
    for code, quantity in data.extras:
        option = EXTRAS.get(code)
        if option is None:
            raise ValueError(f"unknown extra {code!r}")
        if not 1 <= quantity <= option.max_quantity:
            raise ValueError(f"quantity for {code} must be 1..{option.max_quantity}")
        amount = extra_price(option, quantity, days)
        lines.append(QuoteLine(code, quantity, option.per_day_fils, amount))
    if data.delivery_fils:
        lines.append(QuoteLine("delivery", 1, data.delivery_fils, data.delivery_fils))
    if data.collection_fils:
        lines.append(QuoteLine("collection", 1, data.collection_fils, data.collection_fils))

    subtotal = sum(line.amount_fils for line in lines)
    vat = vat_on(subtotal)
    return Quote(
        rental_days=days,
        day_rates=list(data.day_rates),
        list_price_fils=list_price,
        base_fils=base,
        savings_fils=list_price - base,
        tier=rate_tier(data.day_rates, data.weekly_fils, data.monthly_fils),
        lines=lines,
        subtotal_fils=subtotal,
        vat_fils=vat,
        total_fils=subtotal + vat,
        deposit_fils=data.deposit_fils,
        excess_fils=0 if data.insurance_plan == "full" else data.excess_fils,
        included_km=data.included_km_per_day * days,
        extra_km_fee_fils=data.extra_km_fee_fils,
    )
