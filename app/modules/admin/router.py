from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Query, Request, Response, status
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from app.core.db import SessionDep
from app.core.deps import SettingsDep
from app.core.errors import NotFound
from app.core.jobs import Job
from app.core.timeutil import utcnow
from app.modules.admin import service
from app.modules.admin.schemas import (
    AccountBalance,
    AdminCarOut,
    AdminStats,
    AdminVendorOut,
    CountStat,
    JobOut,
    SettingsIn,
    SettingsOut,
    TrialBalanceOut,
)
from app.modules.auth.deps import AdminUser
from app.modules.auth.models import Role, User
from app.modules.bookings.models import OPEN_STATUSES, Booking
from app.modules.bookings.schemas import BookingListItem
from app.modules.bookings.views import fetch_rows, list_item, list_query
from app.modules.catalog.models import Car, CarStatus, Location, Vendor, VendorStatus
from app.modules.dynamic_pricing.models import MarketEvent
from app.modules.dynamic_pricing.schemas import MarketEventIn, MarketEventOut
from app.modules.ledger import service as ledger
from app.modules.ledger.models import LedgerAccount, LedgerEntry
from app.modules.licence.models import LicenceCountryRule
from app.modules.licence.schemas import CountryRuleIn, CountryRuleOut
from app.modules.licence.service import as_policy

router = APIRouter(prefix="/api/admin", tags=["admin"])


async def _count(session: AsyncSession, *conditions: ColumnElement[bool]) -> int:
    value = await session.scalar(select(func.count()).where(*conditions))
    return int(value or 0)


@router.get("/stats", response_model=AdminStats)
async def stats(request: Request, user: AdminUser, session: SessionDep) -> AdminStats:
    now = utcnow()
    month_ago = now - timedelta(days=30)
    gmv = await session.scalar(
        select(func.coalesce(func.sum(Booking.total_fils), 0)).where(
            Booking.confirmed_at >= month_ago
        )
    )
    commission = await session.scalar(
        select(func.coalesce(func.sum(LedgerEntry.amount_fils), 0)).where(
            LedgerEntry.account == LedgerAccount.COMMISSION, LedgerEntry.created_at >= month_ago
        )
    )
    _, unbalanced = await ledger.trial_balance(session)
    return AdminStats(
        customers=await _count(session, User.role == Role.CUSTOMER),
        vendors=CountStat(
            total=await _count(session, Vendor.id.is_not(None)),
            active=await _count(session, Vendor.status == VendorStatus.APPROVED),
            pending=await _count(session, Vendor.status == VendorStatus.PENDING),
        ),
        cars=CountStat(
            total=await _count(session, Car.id.is_not(None)),
            active=await _count(session, Car.status == CarStatus.ACTIVE),
            pending=await _count(session, Car.status == CarStatus.PENDING),
        ),
        bookings_total=await _count(session, Booking.id.is_not(None)),
        bookings_open=await _count(session, Booking.status.in_(OPEN_STATUSES)),
        bookings_30d=await _count(session, Booking.created_at >= month_ago),
        gmv_30d_fils=int(gmv or 0),
        commission_30d_fils=-int(commission or 0),
        ledger_balanced=unbalanced == 0,
        jobs_queued=await _count(session, Job.status == "queued"),
        jobs_dead=await _count(session, Job.status == "dead"),
        ai_status=request.app.state.vision.status(),
        payment_provider=request.app.state.gateway.name,
    )


async def _vendor_out(session: AsyncSession, vendor: Vendor) -> AdminVendorOut:
    return AdminVendorOut(
        id=vendor.id,
        name=vendor.name,
        slug=vendor.slug,
        status=vendor.status,
        email=vendor.email,
        phone=vendor.phone,
        trade_licence_no=vendor.trade_licence_no,
        commission_bps=vendor.commission_bps,
        cars=await _count(session, Car.vendor_id == vendor.id),
        created_at=vendor.created_at,
        approved_at=vendor.approved_at,
    )


@router.get("/vendors", response_model=list[AdminVendorOut])
async def list_vendors(
    user: AdminUser,
    session: SessionDep,
    status_filter: Annotated[
        Literal["pending", "approved", "suspended"] | None, Query(alias="status")
    ] = None,
) -> list[AdminVendorOut]:
    stmt = select(Vendor).order_by(Vendor.status, Vendor.name)
    if status_filter:
        stmt = stmt.where(Vendor.status == status_filter)
    return [await _vendor_out(session, vendor) for vendor in (await session.scalars(stmt)).all()]


async def _set_vendor_status(
    session: AsyncSession, vendor_id: uuid.UUID, new_status: str
) -> AdminVendorOut:
    vendor = await session.get(Vendor, vendor_id)
    if vendor is None:
        raise NotFound("Rental company not found.", code="VENDOR_NOT_FOUND")
    vendor.status = new_status
    if new_status == VendorStatus.APPROVED and vendor.approved_at is None:
        vendor.approved_at = utcnow()
    await session.commit()
    return await _vendor_out(session, vendor)


@router.post("/vendors/{vendor_id}/approve", response_model=AdminVendorOut)
async def approve_vendor(
    vendor_id: uuid.UUID, user: AdminUser, session: SessionDep
) -> AdminVendorOut:
    return await _set_vendor_status(session, vendor_id, VendorStatus.APPROVED)


@router.post("/vendors/{vendor_id}/suspend", response_model=AdminVendorOut)
async def suspend_vendor(
    vendor_id: uuid.UUID, user: AdminUser, session: SessionDep
) -> AdminVendorOut:
    """Suspended companies disappear from search; existing bookings are unaffected."""
    return await _set_vendor_status(session, vendor_id, VendorStatus.SUSPENDED)


@router.get("/cars", response_model=list[AdminCarOut])
async def list_cars(
    user: AdminUser,
    session: SessionDep,
    status_filter: Annotated[
        Literal["pending", "active", "inactive", "rejected"] | None, Query(alias="status")
    ] = None,
) -> list[AdminCarOut]:
    stmt = (
        select(Car, Vendor.name, Location.code)
        .join(Vendor, Vendor.id == Car.vendor_id)
        .join(Location, Location.id == Car.location_id)
        .order_by(Car.created_at.desc())
    )
    if status_filter:
        stmt = stmt.where(Car.status == status_filter)
    rows = (await session.execute(stmt.limit(200))).all()
    return [_car_out(car, vendor_name, code) for car, vendor_name, code in rows]


def _car_out(car: Car, vendor_name: str, location_code: str) -> AdminCarOut:
    return AdminCarOut(
        id=car.id,
        title=car.title,
        year=car.year,
        category=car.category,
        status=car.status,
        daily_rate_fils=car.daily_rate_fils,
        deposit_fils=car.deposit_fils,
        image=car.images[0] if car.images else None,
        vendor_name=vendor_name,
        location_code=location_code,
        created_at=car.created_at,
    )


async def _set_car_status(session: AsyncSession, car_id: int, new_status: str) -> AdminCarOut:
    row = (
        await session.execute(
            select(Car, Vendor.name, Location.code)
            .join(Vendor, Vendor.id == Car.vendor_id)
            .join(Location, Location.id == Car.location_id)
            .where(Car.id == car_id)
        )
    ).first()
    if row is None:
        raise NotFound("Car not found.", code="CAR_NOT_FOUND")
    car, vendor_name, code = row
    car.status = new_status
    await session.commit()
    return _car_out(car, vendor_name, code)


@router.post("/cars/{car_id}/approve", response_model=AdminCarOut)
async def approve_car(car_id: int, user: AdminUser, session: SessionDep) -> AdminCarOut:
    return await _set_car_status(session, car_id, CarStatus.ACTIVE)


@router.post("/cars/{car_id}/reject", response_model=AdminCarOut)
async def reject_car(car_id: int, user: AdminUser, session: SessionDep) -> AdminCarOut:
    return await _set_car_status(session, car_id, CarStatus.REJECTED)


@router.get("/bookings", response_model=list[BookingListItem])
async def list_bookings(
    user: AdminUser,
    session: SessionDep,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[BookingListItem]:
    rows = await fetch_rows(session, list_query().order_by(Booking.created_at.desc()).limit(limit))
    return [list_item(row, user.role) for row in rows]


@router.get("/settings", response_model=SettingsOut)
async def get_settings_view(
    user: AdminUser, session: SessionDep, settings: SettingsDep
) -> SettingsOut:
    return SettingsOut(
        commission_bps=await service.platform_commission_bps(session, settings),
        default_commission_bps=settings.default_commission_bps,
        hold_minutes=settings.hold_minutes,
        cleaning_buffer_minutes=settings.cleaning_buffer_minutes,
        free_cancellation_hours=settings.free_cancellation_hours,
        deposit_release_days=settings.deposit_release_days,
    )


@router.patch("/settings", response_model=SettingsOut)
async def update_settings(
    body: SettingsIn, user: AdminUser, session: SessionDep, settings: SettingsDep
) -> SettingsOut:
    """Platform commission for new bookings (confirmed bookings keep their snapshot)."""
    await service.set_setting(
        session, service.COMMISSION_KEY, body.commission_bps, updated_by=user.id
    )
    await session.commit()
    return await get_settings_view(user, session, settings)


def _event_out(event: MarketEvent) -> MarketEventOut:
    return MarketEventOut(
        id=event.id,
        name_en=event.name_en,
        name_ar=event.name_ar,
        starts_on=event.starts_on,
        ends_on=event.ends_on,
        uplift_bps=event.uplift_bps,
        categories=list(event.categories) if event.categories else None,
    )


@router.get("/events", response_model=list[MarketEventOut])
async def list_events(user: AdminUser, session: SessionDep) -> list[MarketEventOut]:
    """The UAE demand calendar used by dynamic pricing (approximate, editable dates)."""
    events = (await session.scalars(select(MarketEvent).order_by(MarketEvent.starts_on))).all()
    return [_event_out(event) for event in events]


@router.post("/events", response_model=MarketEventOut, status_code=status.HTTP_201_CREATED)
async def create_event(body: MarketEventIn, user: AdminUser, session: SessionDep) -> MarketEventOut:
    event = MarketEvent(**body.model_dump(by_alias=False))
    session.add(event)
    await session.commit()
    return _event_out(event)


@router.put("/events/{event_id}", response_model=MarketEventOut)
async def update_event(
    event_id: uuid.UUID, body: MarketEventIn, user: AdminUser, session: SessionDep
) -> MarketEventOut:
    event = await session.get(MarketEvent, event_id)
    if event is None:
        raise NotFound("Event not found.", code="EVENT_NOT_FOUND")
    for key, value in body.model_dump(by_alias=False).items():
        setattr(event, key, value)
    await session.commit()
    return _event_out(event)


@router.delete("/events/{event_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_event(event_id: uuid.UUID, user: AdminUser, session: SessionDep) -> Response:
    await session.execute(delete(MarketEvent).where(MarketEvent.id == event_id))
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.put("/licence-rules/{country_code}", response_model=CountryRuleOut)
async def upsert_licence_rule(
    country_code: str, body: CountryRuleIn, user: AdminUser, session: SessionDep
) -> CountryRuleOut:
    """Configurable eligibility table (not legal advice)."""
    code = country_code.upper()[:2]
    rule = await session.get(LicenceCountryRule, code)
    if rule is None:
        rule = LicenceCountryRule(
            country_code=code, name_en=body.name_en, name_ar=body.name_ar, policy=body.policy
        )
        session.add(rule)
    else:
        rule.name_en, rule.name_ar, rule.policy = body.name_en, body.name_ar, body.policy
    await session.commit()
    return CountryRuleOut(
        country_code=code,
        name_en=rule.name_en,
        name_ar=rule.name_ar,
        policy=as_policy(rule.policy) or "idp_required",
    )


@router.delete("/licence-rules/{country_code}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_licence_rule(country_code: str, user: AdminUser, session: SessionDep) -> Response:
    await session.execute(
        delete(LicenceCountryRule).where(LicenceCountryRule.country_code == country_code.upper())
    )
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/ledger", response_model=TrialBalanceOut)
async def trial_balance(user: AdminUser, session: SessionDep) -> TrialBalanceOut:
    """Trial balance: every account's balance; all entries together must sum to zero."""
    balances, unbalanced = await ledger.trial_balance(session)
    total = sum(balances.values())
    return TrialBalanceOut(
        balances=[
            AccountBalance(account=account, balance_fils=value)
            for account, value in sorted(balances.items())
        ],
        total_fils=total,
        unbalanced_transactions=unbalanced,
        balanced=total == 0 and unbalanced == 0,
    )


@router.get("/jobs", response_model=list[JobOut])
async def list_jobs(
    user: AdminUser,
    session: SessionDep,
    status_filter: Annotated[
        Literal["queued", "running", "succeeded", "dead"] | None, Query(alias="status")
    ] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[JobOut]:
    """Recent background jobs (hold expiry, deposit auto-release, pricing refresh...)."""
    stmt = select(Job).order_by(Job.created_at.desc()).limit(limit)
    if status_filter:
        stmt = stmt.where(Job.status == status_filter)
    jobs = (await session.scalars(stmt)).all()
    return [
        JobOut(
            id=job.id,
            kind=job.kind,
            status=job.status,
            attempts=job.attempts,
            max_attempts=job.max_attempts,
            run_at=job.run_at,
            last_error=job.last_error,
            created_at=job.created_at,
            finished_at=job.finished_at,
        )
        for job in jobs
    ]
