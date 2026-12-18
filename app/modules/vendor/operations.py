"""Vendor booking operations: handover, return, deductions, AI damage review, settlement."""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Query, Response, status
from sqlalchemy import or_

from app.core.db import SessionDep
from app.core.deps import SettingsDep
from app.core.errors import NotFound
from app.core.timeutil import dubai_midnight, utcnow
from app.modules.auth.deps import VendorUser, vendor_id_of
from app.modules.bookings.models import Booking
from app.modules.bookings.router import GatewayDep
from app.modules.bookings.schemas import BookingDetail, BookingListItem
from app.modules.bookings.views import (
    Customer,
    booking_detail,
    fetch_rows,
    list_item,
    list_query,
)
from app.modules.damage import service as damage
from app.modules.damage.schemas import (
    ConfirmFindingIn,
    DamageCheckIn,
    DamageFindingOut,
    DamageReportOut,
)
from app.modules.deposits import service as deposits
from app.modules.deposits.schemas import ChargeIn, PickupIn, ReturnIn
from app.modules.licence.router import VisionDep

router = APIRouter(prefix="/api/vendor", tags=["vendor: bookings"])

StatusFilter = Literal[
    "pending", "confirmed", "picked_up", "returned", "settled", "cancelled", "expired"
]


async def _detail(
    session: SessionDep, settings: SettingsDep, user: VendorUser, booking_id: uuid.UUID
) -> BookingDetail:
    booking = await session.get(Booking, booking_id)
    if booking is None:
        raise NotFound("Booking not found.", code="BOOKING_NOT_FOUND")
    deposits.ensure_vendor_booking(user, booking)
    return await booking_detail(session, settings, booking, user, now=utcnow())


@router.get("/bookings", response_model=list[BookingListItem])
async def list_bookings(
    user: VendorUser,
    session: SessionDep,
    status_filter: Annotated[StatusFilter | None, Query(alias="status")] = None,
    start: Annotated[date | None, Query()] = None,
    end: Annotated[date | None, Query()] = None,
    q: Annotated[str | None, Query(max_length=60)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
) -> list[BookingListItem]:
    stmt = list_query().where(Booking.vendor_id == vendor_id_of(user))
    if status_filter:
        stmt = stmt.where(Booking.status == status_filter)
    if start:
        stmt = stmt.where(Booking.return_at >= dubai_midnight(start))
    if end:
        stmt = stmt.where(Booking.pickup_at < dubai_midnight(end + timedelta(days=1)))
    if q:
        term = f"%{q.strip()}%"
        stmt = stmt.where(or_(Booking.reference.ilike(term), Customer.full_name.ilike(term)))
    rows = await fetch_rows(session, stmt.order_by(Booking.pickup_at.desc()).limit(limit))
    return [list_item(row, user.role) for row in rows]


@router.get("/bookings/{booking_id}", response_model=BookingDetail)
async def get_booking(
    booking_id: uuid.UUID, user: VendorUser, session: SessionDep, settings: SettingsDep
) -> BookingDetail:
    return await _detail(session, settings, user, booking_id)


@router.post("/bookings/{booking_id}/pickup", response_model=BookingDetail)
async def pickup(
    booking_id: uuid.UUID,
    body: PickupIn,
    user: VendorUser,
    session: SessionDep,
    settings: SettingsDep,
) -> BookingDetail:
    """Handover: odometer, fuel, photos, checklist, signed agreement and licence check."""
    await deposits.record_pickup(session, user, booking_id, body, now=utcnow())
    await session.commit()
    return await _detail(session, settings, user, booking_id)


@router.post("/bookings/{booking_id}/return", response_model=BookingDetail)
async def return_car(
    booking_id: uuid.UUID,
    body: ReturnIn,
    user: VendorUser,
    session: SessionDep,
    settings: SettingsDep,
) -> BookingDetail:
    """Return inspection. Extra kilometres, missing fuel and late return are charged
    automatically; the deposit stays on hold until settlement."""
    await deposits.record_return(session, settings, user, booking_id, body, now=utcnow())
    await session.commit()
    return await _detail(session, settings, user, booking_id)


@router.post(
    "/bookings/{booking_id}/charges",
    response_model=BookingDetail,
    status_code=status.HTTP_201_CREATED,
)
async def add_charge(
    booking_id: uuid.UUID,
    body: ChargeIn,
    user: VendorUser,
    session: SessionDep,
    settings: SettingsDep,
) -> BookingDetail:
    """Salik tolls, traffic fines, damage or other deductions from the deposit."""
    await deposits.add_charge(session, user, booking_id, body, now=utcnow())
    await session.commit()
    return await _detail(session, settings, user, booking_id)


@router.delete("/bookings/{booking_id}/charges/{charge_id}", response_model=BookingDetail)
async def void_charge(
    booking_id: uuid.UUID,
    charge_id: uuid.UUID,
    user: VendorUser,
    session: SessionDep,
    settings: SettingsDep,
) -> BookingDetail:
    await deposits.void_charge(session, user, booking_id, charge_id, now=utcnow())
    await session.commit()
    return await _detail(session, settings, user, booking_id)


@router.post("/bookings/{booking_id}/settle", response_model=BookingDetail)
async def settle(
    booking_id: uuid.UUID,
    user: VendorUser,
    session: SessionDep,
    settings: SettingsDep,
    gateway: GatewayDep,
) -> BookingDetail:
    """Captures the deductions from the deposit hold and releases the rest to the customer."""
    await deposits.settle(session, settings, gateway, booking_id, actor=user, now=utcnow())
    await session.commit()
    return await _detail(session, settings, user, booking_id)


@router.post(
    "/bookings/{booking_id}/damage-checks",
    response_model=DamageReportOut,
    status_code=status.HTTP_201_CREATED,
)
async def run_damage_check(
    booking_id: uuid.UUID,
    body: DamageCheckIn,
    user: VendorUser,
    session: SessionDep,
    vision: VisionDep,
) -> DamageReportOut:
    """Claude compares a pickup and a return photo of the same angle and suggests new damage.
    `demo: true` analyses the bundled sample pair instead (clearly labelled `source: demo`).
    Nothing is charged until each suggestion is confirmed."""
    report = await damage.run_check(session, vision, user, booking_id, body, now=utcnow())
    await session.commit()
    return report


@router.get("/bookings/{booking_id}/damage-checks", response_model=list[DamageReportOut])
async def list_damage_checks(
    booking_id: uuid.UUID, user: VendorUser, session: SessionDep
) -> list[DamageReportOut]:
    booking = await session.get(Booking, booking_id)
    if booking is None:
        raise NotFound("Booking not found.", code="BOOKING_NOT_FOUND")
    deposits.ensure_vendor_booking(user, booking)
    return await damage.reports_for(session, booking.id)


@router.post("/damage-findings/{finding_id}/confirm", response_model=DamageFindingOut)
async def confirm_finding(
    finding_id: uuid.UUID, body: ConfirmFindingIn, user: VendorUser, session: SessionDep
) -> DamageFindingOut:
    """Human in the loop: turns a suggestion into a damage charge for the amount you set."""
    out = await damage.confirm_finding(session, user, finding_id, body.amount_fils, now=utcnow())
    await session.commit()
    return out


@router.post("/damage-findings/{finding_id}/dismiss", response_model=DamageFindingOut)
async def dismiss_finding(
    finding_id: uuid.UUID, user: VendorUser, session: SessionDep
) -> DamageFindingOut:
    out = await damage.dismiss_finding(session, user, finding_id, now=utcnow())
    await session.commit()
    return out


public_router = APIRouter(prefix="/api/damage", tags=["vendor: bookings"])


@public_router.get(
    "/samples/{kind}.jpg",
    response_class=Response,
    responses={200: {"content": {"image/jpeg": {}}}},
)
async def damage_sample(kind: Literal["pickup", "return"]) -> Response:
    """Generated sample photos used by the damage-check demo."""
    return Response(
        damage.sample_image(kind),
        media_type="image/jpeg",
        headers={"Cache-Control": "public, max-age=86400"},
    )
