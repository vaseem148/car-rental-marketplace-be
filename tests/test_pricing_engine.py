"""Pricing engine: examples plus Hypothesis properties."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app.core.money import div_round_half_up, vat_on
from app.modules.pricing.engine import (
    QuoteInput,
    base_price,
    build_quote,
    rental_days,
    transfer_fee_fils,
)

T0 = datetime(2026, 1, 10, 10, tzinfo=UTC)
rates = st.lists(st.integers(min_value=5_000, max_value=600_000), min_size=1, max_size=90)


def quote(day_rates: list[int], **kw: object) -> QuoteInput:
    daily = day_rates[0]
    values: dict[str, object] = {
        "day_rates": day_rates,
        "weekly_fils": daily * 6,
        "monthly_fils": daily * 22,
        "insurance_plan": "standard",
        "full_cdw_daily_fils": 3_500,
        "excess_fils": 200_000,
        "deposit_fils": 150_000,
        "included_km_per_day": 250,
        "extra_km_fee_fils": 75,
    }
    values.update(kw)
    return QuoteInput(**values)  # type: ignore[arg-type]


def test_rental_days_counts_started_24_hour_periods() -> None:
    assert rental_days(T0, T0 + timedelta(hours=3)) == 1
    assert rental_days(T0, T0 + timedelta(days=3)) == 3
    assert rental_days(T0, T0 + timedelta(days=3, minutes=1)) == 4
    with pytest.raises(ValueError, match="after pickup"):
        rental_days(T0, T0)


def test_weekly_and_monthly_caps() -> None:
    daily = 10_000
    assert base_price([daily] * 6, daily * 6, daily * 22) == 60_000
    assert base_price([daily] * 7, daily * 6, daily * 22) == 60_000  # a week costs six days
    assert base_price([daily] * 30, daily * 6, daily * 22) == 220_000  # a month costs 22 days


def test_quote_lines_and_vat() -> None:
    result = build_quote(
        quote(
            [20_000] * 3,
            insurance_plan="full",
            extras=[("child_seat", 1)],
            delivery_fils=5_000,
        )
    )
    codes = [line.code for line in result.lines]
    assert codes == ["rental", "full_cdw", "child_seat", "delivery"]
    assert result.subtotal_fils == 60_000 + 10_500 + 7_500 + 5_000
    assert result.vat_fils == vat_on(result.subtotal_fils) == 4_150
    assert result.total_fils == result.subtotal_fils + result.vat_fils
    assert result.excess_fils == 0  # full CDW: zero excess
    assert result.deposit_fils == 150_000  # the deposit is a hold, never part of the total


def test_transfer_fee_is_rounded_and_bounded() -> None:
    assert transfer_fee_fils(0.2) == 0
    assert transfer_fee_fils(5) == 3_500  # minimum AED 35
    assert transfer_fee_fils(31.3) == 6_500  # AED 2/km rounded to AED 5
    assert transfer_fee_fils(400) == 15_000  # maximum AED 150


@given(rates)
def test_base_price_never_exceeds_list_price(day_rates: list[int]) -> None:
    daily = day_rates[0]
    assert 0 < base_price(day_rates, daily * 6, daily * 22) <= sum(day_rates)


@given(st.integers(min_value=5_000, max_value=600_000), st.integers(min_value=1, max_value=89))
def test_longer_rentals_never_cost_less(daily: int, days: int) -> None:
    shorter = base_price([daily] * days, daily * 6, daily * 22)
    longer = base_price([daily] * (days + 1), daily * 6, daily * 22)
    assert longer >= shorter


@given(
    rates,
    st.sampled_from(["standard", "full"]),
    st.lists(st.sampled_from(["child_seat", "additional_driver", "gps"]), unique=True),
    st.integers(min_value=0, max_value=15_000),
)
def test_quote_totals_are_consistent(
    day_rates: list[int], plan: str, extras: list[str], delivery: int
) -> None:
    result = build_quote(
        quote(
            day_rates,
            insurance_plan=plan,
            extras=[(code, 1) for code in extras],
            delivery_fils=delivery,
        )
    )
    assert result.subtotal_fils == sum(line.amount_fils for line in result.lines)
    assert result.vat_fils == div_round_half_up(result.subtotal_fils * 500, 10_000)
    assert result.total_fils == result.subtotal_fils + result.vat_fils
    assert result.savings_fils == result.list_price_fils - result.base_fils >= 0
    assert result.rental_days == len(day_rates)
