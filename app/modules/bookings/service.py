"""Booking lifecycle.

    pending (15-minute hold) --pay--> confirmed --pickup--> picked_up --return--> returned
        |                               |                                            |
        +--expire/cancel--> expired/cancelled <--cancel--+                    settle--> settled

Double booking is impossible by construction: every booking inserts a `car_blocks` row and the
exclusion constraint rejects overlapping active blocks for the same car (SQLSTATE 23P01), which
this module turns into a clean 409 `CAR_UNAVAILABLE`.
"""

from __future__ import annotations

import secrets
import uuid
from datetime import datetime, timedelta
from typing import Any

import structlog
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import jobs
from app.core.config import Settings
from app.core.db import EXCLUSION_VIOLATION, pg_error_code
from app.core.errors import Conflict, Forbidden, NotFound, Unprocessable
from app.core.metrics import BOOKING_CONFLICTS, BOOKING_HOLDS, BOOKINGS_CONFIRMED
from app.modules.admin.service import commission_bps_for_vendor
from app.modules.auth.models import Role, User
from app.modules.bookings.models import Booking, BookingEvent, BookingStatus
from app.modules.bookings.policy import cancellation_outcome
from app.modules.bookings.schemas import BookingCreateIn, CancellationPreview
from app.modules.catalog import service as catalog
from app.modules.catalog.models import BlockStatus, CarBlock
from app.modules.deposits.models import Deposit
from app.modules.ledger import service as ledger
from app.modules.licence.service import eligibility_for_rental
from app.modules.payments.gateway import PaymentError, PaymentGateway
from app.modules.payments.models import Payment

log = structlog.get_logger(__name__)

_REFERENCE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O or 1/I


def new_reference() -> str:
    return "SY-" + "".join(secrets.choice(_REFERENCE_ALPHABET) for _ in range(6))


def car_unavailable(guard: str) -> Conflict:
    return Conflict(
        "Sorry, this car is already booked for part of that time. "
        "Try different dates or another car.",
        code="CAR_UNAVAILABLE",
        details={"guard": guard},
    )


def add_event(
    session: AsyncSession,
    booking_id: uuid.UUID,
    type_: str,
    *,
    actor: User | None = None,
    actor_role: str | None = None,
    data: dict[str, Any] | None = None,
    at: datetime,
) -> None:
    event = BookingEvent(
        booking_id=booking_id,
        type=type_,
        actor_role=actor.role if actor else actor_role,
        actor_id=actor.id if actor else None,
        data=data or {},
        created_at=at,
    )
    session.add(event)


async def lock_booking(session: AsyncSession, booking_id: uuid.UUID) -> Booking:
    booking = await session.scalar(
        select(Booking).where(Booking.id == booking_id).with_for_update()
    )
    if booking is None:
        raise NotFound("Booking not found.", code="BOOKING_NOT_FOUND")
    return booking


def ensure_can_view(user: User, booking: Booking) -> None:
    allowed = (
        user.role == Role.ADMIN
        or (user.role == Role.CUSTOMER and booking.customer_id == user.id)
        or (user.role == Role.VENDOR and booking.vendor_id == user.vendor_id)
    )
    if not allowed:
        # 404 rather than 403: do not reveal that the booking exists.
        raise NotFound("Booking not found.", code="BOOKING_NOT_FOUND")


async def set_block_status(
    session: AsyncSession, booking_id: uuid.UUID, status: BlockStatus, *, only_active: bool = True
) -> None:
    stmt = update(CarBlock).where(CarBlock.booking_id == booking_id)
    if only_active:
        stmt = stmt.where(CarBlock.status.in_([BlockStatus.HOLD, BlockStatus.BOOKED]))
    await session.execute(stmt.values(status=status))


async def expire_stale_holds(
    session: AsyncSession,
    *,
    now: datetime,
    car_id: int | None = None,
    booking_id: uuid.UUID | None = None,
) -> int:
    """Expires unpaid holds whose 15 minutes are up and frees their time on the car.
    Runs from the job queue and lazily before a new hold on the same car."""
    stmt = (
        update(Booking)
        .where(Booking.status == BookingStatus.PENDING, Booking.hold_expires_at <= now)
        .values(status=BookingStatus.EXPIRED)
        .returning(Booking.id)
    )
    if car_id is not None:
        stmt = stmt.where(Booking.car_id == car_id)
    if booking_id is not None:
        stmt = stmt.where(Booking.id == booking_id)
    expired = list((await session.scalars(stmt)).all())
    if expired:
        await session.execute(
            update(CarBlock)
            .where(CarBlock.booking_id.in_(expired), CarBlock.status == BlockStatus.HOLD)
            .values(status=BlockStatus.RELEASED)
        )
        for expired_id in expired:
            add_event(session, expired_id, "hold_expired", actor_role="system", at=now)
    return len(expired)


@jobs.job_handler("expire_hold")
async def expire_hold_job(ctx: jobs.JobContext, payload: dict[str, Any]) -> None:
    await expire_stale_holds(ctx.session, now=ctx.now, booking_id=uuid.UUID(payload["bookingId"]))


@jobs.job_handler("sweep_expired_holds", every_seconds=60)
async def sweep_expired_holds(ctx: jobs.JobContext, _: dict[str, Any]) -> None:
    count = await expire_stale_holds(ctx.session, now=ctx.now)
    if count:
        log.info("holds_expired", count=count)


async def create_hold(
    session: AsyncSession, settings: Settings, user: User, body: BookingCreateIn, *, now: datetime
) -> Booking:
    """Prices the rental and reserves the car for HOLD_MINUTES. Does not commit."""
    car, vendor, window, quote, quote_out = await catalog.quote_for_car(
        session, settings, body.car_id, body, now=now
    )

    eligibility = await eligibility_for_rental(
        session,
        user.id,
        min_age=car.min_driver_age,
        pickup_at=window.pickup_at,
        return_at=window.return_at,
    )
    if eligibility is not None and eligibility.status == "ineligible":
        raise Unprocessable(
            "Your driving licence does not meet this car's requirements.",
            code="LICENCE_INELIGIBLE",
            details=[
                {"code": check.code, "message": check.message}
                for check in eligibility.checks
                if check.severity == "block"
            ],
        )

    await expire_stale_holds(session, now=now, car_id=car.id)
    if not quote_out.available and not await catalog.is_available(
        session, car.id, window, settings
    ):
        BOOKING_CONFLICTS.inc()
        raise car_unavailable("availability_check")

    booking = Booking(
        created_at=now,
        reference=new_reference(),
        customer_id=user.id,
        car_id=car.id,
        vendor_id=vendor.id,
        pickup_location_id=quote_out.pickup_location.id,
        return_location_id=quote_out.return_location.id,
        pickup_at=window.pickup_at,
        return_at=window.return_at,
        status=BookingStatus.PENDING,
        hold_expires_at=now + timedelta(minutes=settings.hold_minutes),
        insurance_plan=body.insurance_plan,
        extras=[{"code": extra.code, "quantity": extra.quantity} for extra in body.extras],
        quote=quote_out.model_dump(mode="json", by_alias=True),
        rental_days=quote.rental_days,
        subtotal_fils=quote.subtotal_fils,
        vat_fils=quote.vat_fils,
        total_fils=quote.total_fils,
        deposit_fils=car.deposit_fils,
        licence_status=eligibility.status if eligibility else "missing",
        requires_licence_review=eligibility is None or eligibility.status != "eligible",
    )
    session.add(booking)
    await session.flush()

    session.add(
        CarBlock(
            created_at=now,
            car_id=car.id,
            kind="booking",
            booking_id=booking.id,
            period=Range(window.pickup_at, window.block_end(settings), bounds="[)"),
            status=BlockStatus.HOLD,
            created_by=user.id,
        )
    )
    try:
        await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        if pg_error_code(exc) == EXCLUSION_VIOLATION:
            BOOKING_CONFLICTS.inc()
            raise car_unavailable("exclusion_constraint") from exc
        raise

    add_event(
        session,
        booking.id,
        "hold_created",
        actor=user,
        data={
            "holdExpiresAt": booking.hold_expires_at.isoformat()
            if booking.hold_expires_at
            else None,
            "totalFils": booking.total_fils,
        },
        at=now,
    )
    await jobs.enqueue(
        session,
        "expire_hold",
        {"bookingId": str(booking.id)},
        run_at=booking.hold_expires_at,
        dedupe_key=f"expire_hold:{booking.id}",
    )
    BOOKING_HOLDS.inc()
    return booking


async def pay(
    session: AsyncSession,
    settings: Settings,
    gateway: PaymentGateway,
    user: User,
    booking_id: uuid.UUID,
    *,
    payment_method: str,
    idempotency_key: str,
    now: datetime,
) -> Booking:
    """Captures the rental and authorises (holds) the security deposit, then confirms."""
    booking = await lock_booking(session, booking_id)
    if booking.customer_id != user.id:
        raise NotFound("Booking not found.", code="BOOKING_NOT_FOUND")
    if booking.status == BookingStatus.CONFIRMED:
        raise Conflict("This booking is already paid.", code="ALREADY_PAID")
    if booking.status != BookingStatus.PENDING:
        raise Conflict("This booking can no longer be paid.", code="BOOKING_NOT_PAYABLE")
    if booking.hold_expires_at is None or booking.hold_expires_at <= now:
        raise Conflict(
            "Your 15-minute hold has expired. Please start a new booking.", code="HOLD_EXPIRED"
        )

    commission_bps = await commission_bps_for_vendor(session, settings, booking.vendor_id)
    metadata = {"booking": booking.reference}
    charge = await gateway.charge(
        amount_fils=booking.total_fils,
        description=f"Sayyara rental {booking.reference}",
        payment_method=payment_method,
        idempotency_key=f"{booking.id}:{idempotency_key}:charge",
        metadata=metadata,
    )
    hold = None
    if booking.deposit_fils > 0:
        try:
            hold = await gateway.authorize(
                amount_fils=booking.deposit_fils,
                description=f"Sayyara security deposit {booking.reference}",
                payment_method=payment_method,
                idempotency_key=f"{booking.id}:{idempotency_key}:deposit",
                metadata=metadata,
            )
        except PaymentError:
            await gateway.refund(
                charge_ref=charge.reference,
                amount_fils=booking.total_fils,
                idempotency_key=f"{booking.id}:{idempotency_key}:charge-refund",
            )
            raise

    charge_payment = Payment(
        created_at=now,
        booking_id=booking.id,
        kind="charge",
        provider=charge.provider,
        provider_ref=charge.reference,
        amount_fils=booking.total_fils,
        status=charge.status,
    )
    session.add(charge_payment)
    deposit = Deposit(created_at=now, booking_id=booking.id, amount_fils=booking.deposit_fils)
    if hold is not None:
        hold_payment = Payment(
            created_at=now,
            booking_id=booking.id,
            kind="authorization",
            provider=hold.provider,
            provider_ref=hold.reference,
            amount_fils=booking.deposit_fils,
            status=hold.status,
        )
        session.add(hold_payment)
        await session.flush()
        deposit.status = "authorized"
        deposit.authorization_payment_id = hold_payment.id
        deposit.authorized_at = now
    else:
        deposit.status = "released"
    session.add(deposit)

    booking.status = BookingStatus.CONFIRMED
    booking.confirmed_at = now
    booking.hold_expires_at = None
    booking.commission_bps = commission_bps
    await set_block_status(session, booking.id, BlockStatus.BOOKED)

    await ledger.post(
        session,
        kind="rental_payment",
        booking_id=booking.id,
        memo=f"Rental {booking.reference}",
        postings=ledger.rental_payment_postings(
            total_fils=booking.total_fils,
            subtotal_fils=booking.subtotal_fils,
            vat_fils=booking.vat_fils,
            commission_bps=commission_bps,
            vendor_id=booking.vendor_id,
        ),
        at=now,
    )
    add_event(
        session,
        booking.id,
        "payment_captured",
        actor=user,
        data={"amountFils": booking.total_fils},
        at=now,
    )
    if hold is not None:
        add_event(
            session,
            booking.id,
            "deposit_authorized",
            actor=user,
            data={"amountFils": booking.deposit_fils},
            at=now,
        )
    add_event(session, booking.id, "confirmed", actor=user, at=now)
    await session.flush()
    BOOKINGS_CONFIRMED.inc()
    return booking


def cancellation_preview(
    booking: Booking, user: User, settings: Settings, *, now: datetime
) -> CancellationPreview | None:
    if booking.status not in (BookingStatus.PENDING, BookingStatus.CONFIRMED):
        return None
    if booking.status == BookingStatus.PENDING:
        return CancellationPreview(
            allowed=True, fee_fils=0, refund_fils=0, free=True, free_until=booking.pickup_at
        )
    outcome = cancellation_outcome(
        total_paid_fils=booking.total_fils,
        rental_days=booking.rental_days,
        pickup_at=booking.pickup_at,
        cancelled_at=now,
        free_hours=settings.free_cancellation_hours,
    )
    if user.role == Role.CUSTOMER and now >= booking.pickup_at:
        return CancellationPreview(
            allowed=False,
            fee_fils=booking.total_fils,
            refund_fils=0,
            free=False,
            free_until=outcome.free_until,
            reason="The pickup time has passed.",
        )
    if user.role != Role.CUSTOMER:
        return CancellationPreview(
            allowed=True,
            fee_fils=0,
            refund_fils=booking.total_fils,
            free=True,
            free_until=outcome.free_until,
        )
    return CancellationPreview(
        allowed=True,
        fee_fils=outcome.fee_fils,
        refund_fils=outcome.refund_fils,
        free=outcome.free,
        free_until=outcome.free_until,
    )


async def cancel(
    session: AsyncSession,
    settings: Settings,
    gateway: PaymentGateway,
    user: User,
    booking_id: uuid.UUID,
    *,
    reason: str | None,
    now: datetime,
) -> Booking:
    """Customer cancellations follow the policy (free until 48 h before pickup, then one day);
    vendor and admin cancellations refund in full. The deposit hold is always voided."""
    booking = await lock_booking(session, booking_id)
    ensure_can_view(user, booking)
    preview = cancellation_preview(booking, user, settings, now=now)
    if preview is None:
        raise Conflict("This booking can no longer be cancelled.", code="NOT_CANCELLABLE")
    if not preview.allowed:
        raise Conflict(preview.reason or "Too late to cancel.", code="TOO_LATE_TO_CANCEL")

    if booking.status == BookingStatus.CONFIRMED:
        charge = await session.scalar(
            select(Payment).where(Payment.booking_id == booking.id, Payment.kind == "charge")
        )
        if preview.refund_fils > 0 and charge is not None:
            refund = await gateway.refund(
                charge_ref=charge.provider_ref,
                amount_fils=preview.refund_fils,
                idempotency_key=f"{booking.id}:cancel-refund",
            )
            session.add(
                Payment(
                    created_at=now,
                    booking_id=booking.id,
                    kind="refund",
                    provider=refund.provider,
                    provider_ref=refund.reference,
                    amount_fils=preview.refund_fils,
                    status=refund.status,
                    parent_id=charge.id,
                )
            )
            await ledger.post(
                session,
                kind="cancellation_refund",
                booking_id=booking.id,
                memo=f"Refund {booking.reference}",
                postings=ledger.refund_postings(
                    refund_fils=preview.refund_fils,
                    subtotal_fils=booking.subtotal_fils,
                    vat_fils=booking.vat_fils,
                    commission_bps=booking.commission_bps or 0,
                    vendor_id=booking.vendor_id,
                ),
                at=now,
            )
        await void_deposit(session, gateway, booking, actor=user, now=now)

    booking.status = BookingStatus.CANCELLED
    booking.cancelled_at = now
    booking.cancelled_by = user.role
    booking.cancel_reason = reason
    booking.cancellation_fee_fils = preview.fee_fils
    booking.refund_fils = preview.refund_fils
    booking.hold_expires_at = None
    await set_block_status(session, booking.id, BlockStatus.RELEASED)
    add_event(
        session,
        booking.id,
        "cancelled",
        actor=user,
        data={"feeFils": preview.fee_fils, "refundFils": preview.refund_fils, "reason": reason},
        at=now,
    )
    await session.flush()
    return booking


async def void_deposit(
    session: AsyncSession,
    gateway: PaymentGateway,
    booking: Booking,
    *,
    actor: User | None,
    now: datetime,
) -> None:
    deposit = await session.scalar(
        select(Deposit).where(Deposit.booking_id == booking.id).with_for_update()
    )
    if deposit is None or deposit.status != "authorized":
        return
    authorization = await session.get(Payment, deposit.authorization_payment_id)
    if authorization is not None:
        result = await gateway.void(
            authorization_ref=authorization.provider_ref,
            idempotency_key=f"{booking.id}:deposit-void",
        )
        session.add(
            Payment(
                created_at=now,
                booking_id=booking.id,
                kind="release",
                provider=result.provider,
                provider_ref=result.reference,
                amount_fils=deposit.amount_fils,
                status="released",
                parent_id=authorization.id,
            )
        )
    deposit.status = "voided"
    deposit.released_fils = deposit.amount_fils
    deposit.settled_at = now
    deposit.settled_by = actor.role if actor else "system"
    add_event(
        session,
        booking.id,
        "deposit_voided",
        actor=actor,
        actor_role=None if actor else "system",
        data={"amountFils": deposit.amount_fils},
        at=now,
    )


def ensure_customer_owns(user: User, booking: Booking) -> None:
    if booking.customer_id != user.id:
        raise Forbidden("This is not your booking.", code="FORBIDDEN")
