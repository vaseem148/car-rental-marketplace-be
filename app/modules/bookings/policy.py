"""Cancellation policy as a pure function (property-tested)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from app.core.money import div_round_half_up


@dataclass(frozen=True)
class CancellationOutcome:
    fee_fils: int
    refund_fils: int
    free: bool
    free_until: datetime


def free_cancellation_deadline(pickup_at: datetime, free_hours: int = 48) -> datetime:
    return pickup_at - timedelta(hours=free_hours)


def cancellation_outcome(
    *,
    total_paid_fils: int,
    rental_days: int,
    pickup_at: datetime,
    cancelled_at: datetime,
    free_hours: int = 48,
) -> CancellationOutcome:
    """Free until `free_hours` before pickup; after that one rental day is charged
    (the paid total divided by the number of days, rounded half up, never more than paid)."""
    if total_paid_fils < 0 or rental_days < 1:
        raise ValueError("invalid booking amounts")
    deadline = free_cancellation_deadline(pickup_at, free_hours)
    if cancelled_at <= deadline:
        fee = 0
    else:
        fee = min(total_paid_fils, div_round_half_up(total_paid_fils, rental_days))
    return CancellationOutcome(
        fee_fils=fee,
        refund_fils=total_paid_fils - fee,
        free=fee == 0,
        free_until=deadline,
    )
