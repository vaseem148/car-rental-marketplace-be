"""Pickup and return inspections, deposit deductions and settlement.

Settlement captures part of the deposit hold (deductions) and releases the rest in one
gateway call, like Stripe's partial capture. Damage is capped at the customer's liability
(the excess with standard cover, nothing with full cover). Untouched holds are released
automatically DEPOSIT_RELEASE_DAYS after return by a scheduled job.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Any

import structlog
from sqlalchemy import func, literal, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import jobs
from app.core.config import Settings
from app.core.errors import Conflict, NotFound, Unprocessable
from app.core.metrics import DEPOSIT_SETTLEMENTS
from app.core.timeutil import ensure_aware
from app.modules.auth.models import User
from app.modules.bookings.models import Booking, BookingStatus
from app.modules.bookings.service import add_event, lock_booking
from app.modules.catalog.models import BlockStatus, Car, CarBlock
from app.modules.damage.models import DamageFinding
from app.modules.deposits.models import BookingCharge, Deposit, Inspection
from app.modules.deposits.policy import (
    Deduction,
    Reading,
    RentalTerms,
    SettlementPlan,
    plan_settlement,
    return_charges,
)
from app.modules.deposits.schemas import ChargeIn, PickupIn, ReturnIn
from app.modules.ledger import service as ledger
from app.modules.payments.gateway import PaymentGateway, build_gateway
from app.modules.payments.models import Payment

log = structlog.get_logger(__name__)

EARLY_PICKUP_WINDOW = timedelta(hours=12)


def ensure_vendor_booking(user: User, booking: Booking) -> None:
    if user.vendor_id is None or booking.vendor_id != user.vendor_id:
        raise NotFound("Booking not found.", code="BOOKING_NOT_FOUND")


def excess_of(booking: Booking) -> int:
    value = booking.quote.get("excessFils", 0)
    return int(value) if isinstance(value, int) else 0


async def active_charges(session: AsyncSession, booking_id: uuid.UUID) -> list[BookingCharge]:
    rows = await session.scalars(
        select(BookingCharge)
        .where(BookingCharge.booking_id == booking_id, BookingCharge.status == "active")
        .order_by(BookingCharge.created_at)
    )
    return list(rows.all())


async def record_pickup(
    session: AsyncSession, user: User, booking_id: uuid.UUID, body: PickupIn, *, now: datetime
) -> Booking:
    booking = await lock_booking(session, booking_id)
    ensure_vendor_booking(user, booking)
    if booking.status != BookingStatus.CONFIRMED:
        raise Conflict("Only confirmed bookings can be picked up.", code="INVALID_STATUS")
    if now < booking.pickup_at - EARLY_PICKUP_WINDOW:
        raise Conflict("It is too early for this pickup.", code="TOO_EARLY_FOR_PICKUP")
    if booking.requires_licence_review and not body.licence_verified:
        raise Unprocessable(
            "Check the customer's driving licence (and IDP if needed) before handing over the car.",
            code="LICENCE_CHECK_REQUIRED",
        )
    if not body.agreement_accepted:
        raise Unprocessable(
            "The customer must accept the rental agreement.", code="AGREEMENT_REQUIRED"
        )

    session.add(
        Inspection(
            booking_id=booking.id,
            kind="pickup",
            odometer_km=body.odometer_km,
            fuel_eighths=body.fuel_eighths,
            photos=body.photos,
            checklist=body.checklist,
            notes=body.notes,
            agreement_accepted=True,
            agreement_signed_name=body.signed_name.strip(),
            recorded_by=user.id,
            recorded_at=now,
        )
    )
    booking.status = BookingStatus.PICKED_UP
    booking.picked_up_at = now
    if body.licence_verified:
        booking.requires_licence_review = False
        booking.licence_status = "verified"
    car = await session.get(Car, booking.car_id)
    if car is not None:
        car.odometer_km = max(car.odometer_km, body.odometer_km)
    add_event(
        session,
        booking.id,
        "picked_up",
        actor=user,
        data={"odometerKm": body.odometer_km, "fuelEighths": body.fuel_eighths},
        at=now,
    )
    await session.flush()
    return booking


async def record_return(
    session: AsyncSession,
    settings: Settings,
    user: User,
    booking_id: uuid.UUID,
    body: ReturnIn,
    *,
    now: datetime,
) -> Booking:
    booking = await lock_booking(session, booking_id)
    ensure_vendor_booking(user, booking)
    if booking.status != BookingStatus.PICKED_UP:
        raise Conflict("Only cars that are out on rental can be returned.", code="INVALID_STATUS")
    returned_at = ensure_aware(body.returned_at) if body.returned_at else now
    if returned_at > now + timedelta(minutes=5) or (
        booking.picked_up_at and returned_at < booking.picked_up_at
    ):
        raise Unprocessable("The return time is not valid.", code="INVALID_RETURN_TIME")
    pickup = await session.scalar(
        select(Inspection).where(Inspection.booking_id == booking.id, Inspection.kind == "pickup")
    )
    if pickup is None:
        raise Conflict("The pickup inspection is missing.", code="PICKUP_INSPECTION_MISSING")
    if body.odometer_km < pickup.odometer_km:
        raise Unprocessable(
            f"The odometer reads less than at pickup ({pickup.odometer_km:,} km).",
            code="ODOMETER_BELOW_PICKUP",
        )
    car = await session.get(Car, booking.car_id)
    if car is None:  # pragma: no cover - cars are never deleted while booked
        raise NotFound("Car not found.")

    terms = RentalTerms(
        rental_days=booking.rental_days,
        included_km_per_day=car.included_km_per_day,
        extra_km_fee_fils=int(booking.quote.get("extraKmFeeFils", car.extra_km_fee_fils)),
        refuel_fee_per_eighth_fils=car.refuel_fee_per_eighth_fils,
        daily_rate_fils=-(
            -int(booking.quote.get("baseFils", car.daily_rate_fils)) // booking.rental_days
        ),
        insurance_plan=booking.insurance_plan,
        excess_fils=excess_of(booking),
    )
    drafts = return_charges(
        terms,
        Reading(pickup.odometer_km, pickup.fuel_eighths),
        Reading(body.odometer_km, body.fuel_eighths),
        booking.return_at,
        returned_at,
    )
    for draft in drafts:
        session.add(
            BookingCharge(
                created_at=now,
                booking_id=booking.id,
                type=draft.type,
                description=draft.description,
                amount_fils=draft.amount_fils,
                vat_fils=draft.vat_fils,
                source="auto",
                incurred_at=returned_at,
                created_by=user.id,
            )
        )
    session.add(
        Inspection(
            booking_id=booking.id,
            kind="return",
            odometer_km=body.odometer_km,
            fuel_eighths=body.fuel_eighths,
            photos=body.photos,
            checklist=body.checklist,
            notes=body.notes,
            recorded_by=user.id,
            recorded_at=now,
        )
    )
    booking.status = BookingStatus.RETURNED
    booking.returned_at = returned_at
    car.odometer_km = max(car.odometer_km, body.odometer_km)

    deposit = await session.scalar(select(Deposit).where(Deposit.booking_id == booking.id))
    if deposit is not None:
        deposit.release_due_at = returned_at + timedelta(days=settings.deposit_release_days)

    # An early return frees the rest of the booked time (plus the cleaning buffer).
    new_end = returned_at + timedelta(minutes=settings.cleaning_buffer_minutes)
    await session.execute(
        update(CarBlock)
        .where(
            CarBlock.booking_id == booking.id,
            CarBlock.status == BlockStatus.BOOKED,
            func.upper(CarBlock.period) > new_end,
            func.lower(CarBlock.period) < new_end,
        )
        .values(period=func.tstzrange(func.lower(CarBlock.period), new_end, literal("[)")))
    )
    add_event(
        session,
        booking.id,
        "returned",
        actor=user,
        data={
            "odometerKm": body.odometer_km,
            "fuelEighths": body.fuel_eighths,
            "autoChargesFils": sum(draft.amount_fils for draft in drafts),
        },
        at=now,
    )
    for draft in drafts:
        add_event(
            session,
            booking.id,
            "charge_added",
            actor=user,
            data={
                "type": draft.type,
                "amountFils": draft.amount_fils,
                "description": draft.description,
            },
            at=now,
        )
    await session.flush()
    return booking


async def add_charge(
    session: AsyncSession, user: User, booking_id: uuid.UUID, body: ChargeIn, *, now: datetime
) -> BookingCharge:
    """Salik tolls, traffic fines, damage or other deductions entered by the vendor."""
    booking = await lock_booking(session, booking_id)
    ensure_vendor_booking(user, booking)
    if booking.status not in (BookingStatus.PICKED_UP, BookingStatus.RETURNED):
        raise Conflict(
            "Charges can be added while the car is out or before the deposit is settled.",
            code="INVALID_STATUS",
        )
    charge = BookingCharge(
        created_at=now,
        booking_id=booking.id,
        type=body.type,
        description=body.description.strip(),
        amount_fils=body.amount_fils,
        vat_fils=0,
        reference=body.reference,
        incurred_at=ensure_aware(body.incurred_at) if body.incurred_at else now,
        source="vendor",
        created_by=user.id,
    )
    session.add(charge)
    await session.flush()
    add_event(
        session,
        booking.id,
        "charge_added",
        actor=user,
        data={"type": body.type, "amountFils": body.amount_fils, "description": charge.description},
        at=now,
    )
    return charge


async def void_charge(
    session: AsyncSession,
    user: User,
    booking_id: uuid.UUID,
    charge_id: uuid.UUID,
    *,
    now: datetime,
) -> None:
    booking = await lock_booking(session, booking_id)
    ensure_vendor_booking(user, booking)
    if booking.status == BookingStatus.SETTLED:
        raise Conflict("The deposit is already settled.", code="ALREADY_SETTLED")
    charge = await session.get(BookingCharge, charge_id)
    if charge is None or charge.booking_id != booking.id or charge.status != "active":
        raise NotFound("Charge not found.", code="CHARGE_NOT_FOUND")
    charge.status = "void"
    if charge.damage_finding_id:
        finding = await session.get(DamageFinding, charge.damage_finding_id)
        if finding is not None:
            finding.status = "dismissed"
    add_event(
        session,
        booking.id,
        "charge_voided",
        actor=user,
        data={"type": charge.type, "amountFils": charge.amount_fils},
        at=now,
    )


def plan_for(
    booking: Booking, deposit: Deposit | None, charges: list[BookingCharge]
) -> SettlementPlan:
    authorized = (
        deposit.amount_fils if deposit is not None and deposit.status == "authorized" else 0
    )
    return plan_settlement(
        authorized,
        [Deduction(charge.type, charge.amount_fils) for charge in charges],
        insurance_plan=booking.insurance_plan,
        excess_fils=excess_of(booking),
    )


async def settle(
    session: AsyncSession,
    settings: Settings,
    gateway: PaymentGateway,
    booking_id: uuid.UUID,
    *,
    actor: User | None,
    now: datetime,
) -> SettlementPlan:
    """Captures deductions from the hold, releases the remainder, charges any shortfall and
    posts it all to the ledger. `actor=None` is the automatic release job."""
    booking = await lock_booking(session, booking_id)
    if actor is not None:
        ensure_vendor_booking(actor, booking)
    if booking.status != BookingStatus.RETURNED:
        raise Conflict("Only returned bookings can be settled.", code="INVALID_STATUS")

    pending_findings = await session.scalar(
        select(func.count()).where(
            DamageFinding.booking_id == booking.id, DamageFinding.status == "suggested"
        )
    )
    if pending_findings:
        if actor is not None:
            raise Conflict(
                "Confirm or dismiss the AI damage suggestions before settling.",
                code="DAMAGE_REVIEW_PENDING",
            )
        await session.execute(
            update(DamageFinding)
            .where(DamageFinding.booking_id == booking.id, DamageFinding.status == "suggested")
            .values(status="dismissed", decided_at=now)
        )

    deposit = await session.scalar(
        select(Deposit).where(Deposit.booking_id == booking.id).with_for_update()
    )
    charges = await active_charges(session, booking.id)
    plan = plan_for(booking, deposit, charges)
    authorization = (
        await session.get(Payment, deposit.authorization_payment_id)
        if deposit is not None and deposit.authorization_payment_id
        else None
    )

    if deposit is not None and deposit.status == "authorized" and authorization is not None:
        if plan.capture_fils > 0:
            captured = await gateway.capture(
                authorization_ref=authorization.provider_ref,
                amount_fils=plan.capture_fils,
                idempotency_key=f"{booking.id}:deposit-capture",
            )
            session.add(
                Payment(
                    created_at=now,
                    booking_id=booking.id,
                    kind="capture",
                    provider=captured.provider,
                    provider_ref=captured.reference,
                    amount_fils=plan.capture_fils,
                    status=captured.status,
                    parent_id=authorization.id,
                )
            )
        else:
            await gateway.void(
                authorization_ref=authorization.provider_ref,
                idempotency_key=f"{booking.id}:deposit-void",
            )
        if plan.release_fils > 0:
            session.add(
                Payment(
                    created_at=now,
                    booking_id=booking.id,
                    kind="release",
                    provider=authorization.provider,
                    provider_ref=authorization.provider_ref,
                    amount_fils=plan.release_fils,
                    status="released",
                    parent_id=authorization.id,
                )
            )

    if plan.outstanding_fils > 0:
        extra = await gateway.charge(
            amount_fils=plan.outstanding_fils,
            description=f"Sayyara deductions above deposit {booking.reference}",
            payment_method=settings.stripe_test_payment_method,
            idempotency_key=f"{booking.id}:outstanding",
            metadata={"booking": booking.reference},
        )
        session.add(
            Payment(
                created_at=now,
                booking_id=booking.id,
                kind="charge",
                provider=extra.provider,
                provider_ref=extra.reference,
                amount_fils=plan.outstanding_fils,
                status=extra.status,
                meta={"reason": "deductions_above_deposit"},
            )
        )

    collected = plan.capture_fils + plan.outstanding_fils
    if collected > 0:
        vat = min(collected, sum(charge.vat_fils for charge in charges if charge.type != "damage"))
        await ledger.post(
            session,
            kind="deposit_deductions",
            booking_id=booking.id,
            memo=f"Deductions {booking.reference}",
            postings=ledger.deduction_postings(
                collected_fils=collected, vat_fils=vat, vendor_id=booking.vendor_id
            ),
            at=now,
        )

    mode = "vendor" if actor is not None else "system"
    if deposit is not None:
        deposit.captured_fils = plan.capture_fils
        deposit.released_fils = plan.release_fils
        deposit.outstanding_fils = plan.outstanding_fils
        if plan.capture_fils == 0:
            deposit.status = "released"
        elif plan.release_fils == 0:
            deposit.status = "captured"
        else:
            deposit.status = "partially_captured"
        deposit.settled_at = now
        deposit.settled_by = mode

    booking.status = BookingStatus.SETTLED
    booking.settled_at = now
    data: dict[str, Any] = {
        "capturedFils": plan.capture_fils,
        "releasedFils": plan.release_fils,
        "outstandingFils": plan.outstanding_fils,
        "damageWaivedFils": plan.damage_waived_fils,
        "mode": mode,
    }
    if plan.capture_fils:
        add_event(
            session,
            booking.id,
            "deposit_captured",
            actor=actor,
            actor_role=None if actor else "system",
            data={"amountFils": plan.capture_fils},
            at=now,
        )
    if plan.release_fils:
        add_event(
            session,
            booking.id,
            "deposit_released",
            actor=actor,
            actor_role=None if actor else "system",
            data={"amountFils": plan.release_fils},
            at=now,
        )
    if plan.outstanding_fils:
        add_event(
            session,
            booking.id,
            "outstanding_charged",
            actor=actor,
            actor_role=None if actor else "system",
            data={"amountFils": plan.outstanding_fils},
            at=now,
        )
    add_event(
        session,
        booking.id,
        "settled",
        actor=actor,
        actor_role=None if actor else "system",
        data=data,
        at=now,
    )
    await session.flush()
    DEPOSIT_SETTLEMENTS.labels(mode).inc()
    return plan


@jobs.job_handler("release_due_deposits", every_seconds=900)
async def release_due_deposits(ctx: jobs.JobContext, _: dict[str, Any]) -> None:
    """Customer protection: deposits are settled automatically DEPOSIT_RELEASE_DAYS after
    return with whatever deductions the vendor entered by then."""
    due = (
        await ctx.session.scalars(
            select(Booking.id)
            .join(Deposit, Deposit.booking_id == Booking.id)
            .where(
                Booking.status == BookingStatus.RETURNED,
                Deposit.release_due_at <= ctx.now,
            )
            .order_by(Deposit.release_due_at)
            .limit(50)
        )
    ).all()
    gateway = build_gateway(ctx.settings)
    for booking_id in due:
        await settle(ctx.session, ctx.settings, gateway, booking_id, actor=None, now=ctx.now)
        await ctx.session.commit()
    if due:
        log.info("deposits_auto_released", count=len(due))
