from __future__ import annotations

import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Request, Response, status
from fastapi.responses import JSONResponse
from sqlalchemy import func, select

from app.core import idempotency
from app.core.db import SessionDep
from app.core.deps import SettingsDep
from app.core.errors import Conflict, NotFound
from app.core.idempotency import IdempotencyKeyDep
from app.core.timeutil import utcnow
from app.modules.auth.deps import CurrentUser, CustomerUser
from app.modules.bookings import service
from app.modules.bookings.models import Booking, BookingStatus
from app.modules.bookings.schemas import (
    BookingCreateIn,
    BookingDetail,
    BookingListItem,
    CancelIn,
    PayIn,
    ReviewIn,
)
from app.modules.bookings.views import booking_detail, fetch_rows, list_item, list_query
from app.modules.catalog.models import Car
from app.modules.payments.gateway import PaymentGateway
from app.modules.reviews.models import Review

router = APIRouter(prefix="/api/bookings", tags=["bookings"])

StatusFilter = Literal[
    "pending", "confirmed", "picked_up", "returned", "settled", "cancelled", "expired"
]


def get_gateway(request: Request) -> PaymentGateway:
    gateway: PaymentGateway = request.app.state.gateway
    return gateway


GatewayDep = Annotated[PaymentGateway, Depends(get_gateway)]


@router.post(
    "",
    response_model=BookingDetail,
    status_code=status.HTTP_201_CREATED,
    responses={409: {"description": "`CAR_UNAVAILABLE`: overlapping booking (no double booking)"}},
)
async def create_booking(
    body: BookingCreateIn,
    user: CustomerUser,
    session: SessionDep,
    settings: SettingsDep,
    key: IdempotencyKeyDep,
    response: Response,
) -> BookingDetail | JSONResponse:
    """Holds the car for 15 minutes at the quoted price. Requires an `Idempotency-Key`.
    Overlapping requests for the same car are rejected by a PostgreSQL exclusion constraint:
    exactly one wins, the others get 409 `CAR_UNAVAILABLE`."""
    scope = "booking:create"
    payload = body.model_dump(mode="json")
    replay = await idempotency.begin(
        session, user_id=user.id, scope=scope, key=key, payload=payload
    )
    if replay is not None:
        return replay
    now = utcnow()
    booking = await service.create_hold(session, settings, user, body, now=now)
    detail = await booking_detail(session, settings, booking, user, now=now)
    await idempotency.complete(
        session,
        user_id=user.id,
        scope=scope,
        key=key,
        status_code=status.HTTP_201_CREATED,
        body=detail.model_dump(mode="json", by_alias=True),
    )
    await session.commit()
    response.headers[idempotency.REPLAY_HEADER] = "false"
    return detail


@router.get("", response_model=list[BookingListItem])
async def list_my_bookings(
    user: CustomerUser,
    session: SessionDep,
    status_filter: Annotated[StatusFilter | None, Query(alias="status")] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> list[BookingListItem]:
    stmt = list_query().where(Booking.customer_id == user.id)
    if status_filter:
        stmt = stmt.where(Booking.status == status_filter)
    rows = await fetch_rows(session, stmt.order_by(Booking.pickup_at.desc()).limit(limit))
    return [list_item(row, user.role) for row in rows]


@router.get("/{booking_id}", response_model=BookingDetail)
async def get_booking(
    booking_id: uuid.UUID, user: CurrentUser, session: SessionDep, settings: SettingsDep
) -> BookingDetail:
    """Full booking: price breakdown, deposit timeline, charges, inspections, payments."""
    booking = await session.get(Booking, booking_id)
    if booking is None:
        raise NotFound("Booking not found.", code="BOOKING_NOT_FOUND")
    service.ensure_can_view(user, booking)
    return await booking_detail(session, settings, booking, user, now=utcnow())


@router.post("/{booking_id}/pay", response_model=BookingDetail)
async def pay_booking(
    booking_id: uuid.UUID,
    body: PayIn,
    user: CustomerUser,
    session: SessionDep,
    settings: SettingsDep,
    gateway: GatewayDep,
    key: IdempotencyKeyDep,
    response: Response,
) -> BookingDetail | JSONResponse:
    """Captures the rental total and places the security-deposit hold (Stripe manual capture,
    or the mock gateway), then confirms the booking. Requires an `Idempotency-Key`."""
    scope = f"booking:pay:{booking_id}"
    replay = await idempotency.begin(
        session, user_id=user.id, scope=scope, key=key, payload=body.model_dump(mode="json")
    )
    if replay is not None:
        return replay
    now = utcnow()
    booking = await service.pay(
        session,
        settings,
        gateway,
        user,
        booking_id,
        payment_method=body.payment_method,
        idempotency_key=key,
        now=now,
    )
    detail = await booking_detail(session, settings, booking, user, now=now)
    await idempotency.complete(
        session,
        user_id=user.id,
        scope=scope,
        key=key,
        status_code=status.HTTP_200_OK,
        body=detail.model_dump(mode="json", by_alias=True),
    )
    await session.commit()
    response.headers[idempotency.REPLAY_HEADER] = "false"
    return detail


@router.post("/{booking_id}/cancel", response_model=BookingDetail)
async def cancel_booking(
    booking_id: uuid.UUID,
    body: CancelIn,
    user: CurrentUser,
    session: SessionDep,
    settings: SettingsDep,
    gateway: GatewayDep,
) -> BookingDetail:
    """Customers: free until 48 h before pickup, then one rental day is kept.
    Vendors and admins: full refund. The deposit hold is voided either way."""
    now = utcnow()
    booking = await service.cancel(
        session, settings, gateway, user, booking_id, reason=body.reason, now=now
    )
    await session.commit()
    return await booking_detail(session, settings, booking, user, now=now)


@router.post(
    "/{booking_id}/review", response_model=BookingDetail, status_code=status.HTTP_201_CREATED
)
async def review_booking(
    booking_id: uuid.UUID,
    body: ReviewIn,
    user: CustomerUser,
    session: SessionDep,
    settings: SettingsDep,
) -> BookingDetail:
    now = utcnow()
    booking = await service.lock_booking(session, booking_id)
    service.ensure_customer_owns(user, booking)
    if booking.status not in (BookingStatus.RETURNED, BookingStatus.SETTLED):
        raise Conflict("You can review a car after returning it.", code="NOT_REVIEWABLE")
    if await session.scalar(select(Review.id).where(Review.booking_id == booking.id)):
        raise Conflict("You already reviewed this rental.", code="ALREADY_REVIEWED")
    session.add(
        Review(
            created_at=now,
            booking_id=booking.id,
            car_id=booking.car_id,
            vendor_id=booking.vendor_id,
            user_id=user.id,
            rating=body.rating,
            comment=(body.comment or "").strip() or None,
        )
    )
    await session.flush()
    stats = (
        await session.execute(
            select(func.avg(Review.rating), func.count()).where(Review.car_id == booking.car_id)
        )
    ).one()
    car = await session.get(Car, booking.car_id, with_for_update=True)
    if car is not None:
        car.rating_avg = round(stats[0], 1) if stats[0] is not None else None
        car.review_count = int(stats[1])
    service.add_event(
        session, booking.id, "reviewed", actor=user, data={"rating": body.rating}, at=now
    )
    await session.commit()
    return await booking_detail(session, settings, booking, user, now=now)
