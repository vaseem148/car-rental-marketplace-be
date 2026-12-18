"""Cancellation, return charges, deposit settlement and ledger postings: examples + properties."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app.modules.bookings.policy import cancellation_outcome
from app.modules.deposits.policy import (
    Deduction,
    Reading,
    RentalTerms,
    plan_settlement,
    return_charges,
)
from app.modules.ledger.service import (
    Posting,
    UnbalancedTransaction,
    deduction_postings,
    ensure_balanced,
    refund_postings,
    rental_payment_postings,
)

PICKUP = datetime(2026, 3, 1, 10, tzinfo=UTC)
VENDOR = uuid.uuid4()


def test_free_until_48_hours_then_one_day() -> None:
    free = cancellation_outcome(
        total_paid_fils=63_000,
        rental_days=3,
        pickup_at=PICKUP,
        cancelled_at=PICKUP - timedelta(hours=48),
    )
    assert (free.fee_fils, free.refund_fils, free.free) == (0, 63_000, True)
    late = cancellation_outcome(
        total_paid_fils=63_000,
        rental_days=3,
        pickup_at=PICKUP,
        cancelled_at=PICKUP - timedelta(hours=47, minutes=59),
    )
    assert (late.fee_fils, late.refund_fils, late.free) == (21_000, 42_000, False)


@given(
    st.integers(min_value=0, max_value=50_000_000),
    st.integers(min_value=1, max_value=90),
    st.integers(min_value=-24 * 30, max_value=24 * 10),
)
def test_cancellation_never_charges_more_than_paid(total: int, days: int, hours: int) -> None:
    outcome = cancellation_outcome(
        total_paid_fils=total,
        rental_days=days,
        pickup_at=PICKUP,
        cancelled_at=PICKUP + timedelta(hours=hours),
    )
    assert 0 <= outcome.fee_fils <= total
    assert outcome.fee_fils + outcome.refund_fils == total
    if hours <= -48:
        assert outcome.fee_fils == 0


TERMS = RentalTerms(
    rental_days=3,
    included_km_per_day=250,
    extra_km_fee_fils=100,
    refuel_fee_per_eighth_fils=7_000,
    daily_rate_fils=30_000,
    insurance_plan="standard",
    excess_fils=300_000,
)


def test_return_charges_for_km_fuel_and_late_return() -> None:
    drafts = return_charges(
        TERMS,
        Reading(10_000, 8),
        Reading(10_900, 6),
        PICKUP + timedelta(days=3),
        PICKUP + timedelta(days=3, hours=3),
    )
    by_type = {draft.type: draft for draft in drafts}
    assert by_type["extra_km"].amount_fils == 15_750  # 150 km x AED 1 + VAT
    assert by_type["fuel"].amount_fils == 14_700  # 2/8 x AED 70 + VAT
    assert by_type["late_return"].amount_fils == 31_500  # one extra day + VAT


def test_on_time_return_within_allowance_has_no_charges() -> None:
    drafts = return_charges(
        TERMS,
        Reading(10_000, 8),
        Reading(10_700, 8),
        PICKUP + timedelta(days=3),
        PICKUP + timedelta(days=3, minutes=30),
    )
    assert drafts == []


def test_full_cdw_waives_damage() -> None:
    plan = plan_settlement(
        250_000,
        [Deduction("damage", 400_000), Deduction("salik", 2_800)],
        insurance_plan="full",
        excess_fils=300_000,
    )
    assert plan.capture_fils == 2_800
    assert plan.damage_waived_fils == 400_000
    assert plan.release_fils == 247_200


amounts = st.integers(min_value=0, max_value=2_000_000)


@given(
    st.integers(min_value=0, max_value=1_000_000),
    st.lists(
        st.tuples(st.sampled_from(["damage", "salik", "fine", "fuel", "extra_km"]), amounts),
        max_size=8,
    ),
    st.sampled_from(["standard", "full"]),
    st.integers(min_value=0, max_value=750_000),
)
def test_settlement_always_balances(
    authorized: int, items: list[tuple[str, int]], plan: str, excess: int
) -> None:
    deductions = [Deduction(kind, amount) for kind, amount in items]
    result = plan_settlement(authorized, deductions, insurance_plan=plan, excess_fils=excess)
    assert result.capture_fils + result.release_fils == authorized
    assert 0 <= result.capture_fils <= authorized
    assert result.capture_fils + result.outstanding_fils == result.deductions_fils
    damage = sum(amount for kind, amount in items if kind == "damage")
    payable_damage = damage - result.damage_waived_fils
    assert payable_damage <= (0 if plan == "full" else excess)


@given(
    st.integers(min_value=1, max_value=10_000_000),
    st.integers(min_value=0, max_value=3_000),
)
def test_ledger_postings_balance(subtotal: int, commission_bps: int) -> None:
    vat = subtotal // 20
    total = subtotal + vat
    payment = rental_payment_postings(
        total_fils=total,
        subtotal_fils=subtotal,
        vat_fils=vat,
        commission_bps=commission_bps,
        vendor_id=VENDOR,
    )
    ensure_balanced(payment)
    refund = refund_postings(
        refund_fils=total // 3,
        subtotal_fils=subtotal,
        vat_fils=vat,
        commission_bps=commission_bps,
        vendor_id=VENDOR,
    )
    ensure_balanced(refund)
    ensure_balanced(deduction_postings(collected_fils=total, vat_fils=vat, vendor_id=VENDOR))


def test_unbalanced_postings_are_rejected() -> None:
    with pytest.raises(UnbalancedTransaction):
        ensure_balanced([Posting("gateway_clearing", 100), Posting("vat_payable", -99)])
