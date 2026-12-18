"""Deposit deductions and settlement as pure functions (property-tested)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from app.core.money import aed, vat_on

LATE_RETURN_GRACE = timedelta(minutes=59)
SECONDS_PER_DAY = 86_400
VATABLE_TYPES = frozenset({"extra_km", "fuel", "late_return"})


@dataclass(frozen=True)
class RentalTerms:
    rental_days: int
    included_km_per_day: int
    extra_km_fee_fils: int
    refuel_fee_per_eighth_fils: int
    daily_rate_fils: int
    insurance_plan: str  # standard | full
    excess_fils: int


@dataclass(frozen=True)
class Reading:
    odometer_km: int
    fuel_eighths: int


@dataclass(frozen=True)
class ChargeDraft:
    type: str
    description: str
    amount_fils: int  # VAT-inclusive
    vat_fils: int


def _with_vat(net: int) -> tuple[int, int]:
    vat = vat_on(net)
    return net + vat, vat


def return_charges(
    terms: RentalTerms,
    pickup: Reading,
    returned: Reading,
    scheduled_return_at: datetime,
    returned_at: datetime,
) -> list[ChargeDraft]:
    """Automatic deductions at return: extra kilometres, missing fuel and late return."""
    drafts: list[ChargeDraft] = []

    driven = max(0, returned.odometer_km - pickup.odometer_km)
    allowance = terms.included_km_per_day * terms.rental_days
    extra_km = max(0, driven - allowance)
    if extra_km and terms.extra_km_fee_fils:
        amount, vat = _with_vat(extra_km * terms.extra_km_fee_fils)
        drafts.append(
            ChargeDraft(
                "extra_km",
                f"{extra_km:,} km over the {allowance:,} km allowance at "
                f"{aed(terms.extra_km_fee_fils)}/km",
                amount,
                vat,
            )
        )

    missing = max(0, pickup.fuel_eighths - returned.fuel_eighths)
    if missing:
        amount, vat = _with_vat(missing * terms.refuel_fee_per_eighth_fils)
        drafts.append(ChargeDraft("fuel", f"Refuel {missing}/8 of a tank", amount, vat))

    late = returned_at - scheduled_return_at - LATE_RETURN_GRACE
    late_seconds = late.days * SECONDS_PER_DAY + late.seconds
    if late_seconds > 0:
        extra_days = -(-late_seconds // SECONDS_PER_DAY)
        amount, vat = _with_vat(extra_days * terms.daily_rate_fils)
        drafts.append(
            ChargeDraft(
                "late_return",
                f"Returned late: {extra_days} extra day{'s' if extra_days > 1 else ''}",
                amount,
                vat,
            )
        )
    return drafts


@dataclass(frozen=True)
class Deduction:
    type: str
    amount_fils: int


@dataclass(frozen=True)
class SettlementPlan:
    deductions_fils: int  # after the insurance cap on damage
    damage_waived_fils: int  # damage above the customer's liability (excess or zero)
    capture_fils: int  # taken from the deposit hold
    release_fils: int  # returned to the card
    outstanding_fils: int  # deductions above the deposit, charged separately


def damage_liability_cap(insurance_plan: str, excess_fils: int) -> int:
    """Standard CDW: the customer pays damage up to the excess. Full CDW: nothing."""
    return 0 if insurance_plan == "full" else excess_fils


def plan_settlement(
    authorized_fils: int,
    deductions: Sequence[Deduction],
    *,
    insurance_plan: str,
    excess_fils: int,
) -> SettlementPlan:
    if authorized_fils < 0 or any(item.amount_fils < 0 for item in deductions):
        raise ValueError("amounts must be non-negative")
    damage = sum(item.amount_fils for item in deductions if item.type == "damage")
    other = sum(item.amount_fils for item in deductions if item.type != "damage")
    damage_payable = min(damage, damage_liability_cap(insurance_plan, excess_fils))
    total = other + damage_payable
    capture = min(total, authorized_fils)
    return SettlementPlan(
        deductions_fils=total,
        damage_waived_fils=damage - damage_payable,
        capture_fils=capture,
        release_fils=authorized_fils - capture,
        outstanding_fils=total - capture,
    )
