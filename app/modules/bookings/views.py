"""Read models for bookings: list rows and the full detail page (shared by customer, vendor
and admin, with role-specific sections)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.config import Settings
from app.modules.auth.models import Role, User
from app.modules.bookings.models import Booking, BookingEvent, BookingStatus
from app.modules.bookings.schemas import (
    BookingDetail,
    BookingListItem,
    CarBrief,
    ChargeOut,
    CustomerBrief,
    DepositOut,
    EventOut,
    InspectionOut,
    PaymentOut,
    ReviewBrief,
    SettlementPreview,
    VendorBrief,
)
from app.modules.bookings.service import cancellation_preview
from app.modules.catalog.models import Car, Location, Vendor
from app.modules.catalog.service import location_out
from app.modules.damage.service import reports_for
from app.modules.deposits.models import BookingCharge, Deposit, Inspection
from app.modules.deposits.service import plan_for
from app.modules.licence.service import eligibility_for_rental, eligibility_out
from app.modules.payments.models import Payment
from app.modules.reviews.models import Review

PickupLocation = aliased(Location, name="pickup_location")
ReturnLocation = aliased(Location, name="return_location")
Customer = aliased(User, name="customer")

Row = tuple[Booking, Car, Vendor, Location, Location, User]
BookingSelect = Select[Booking, Car, Vendor, Location, Location, User]


def list_query() -> BookingSelect:
    return (
        select(Booking, Car, Vendor, PickupLocation, ReturnLocation, Customer)
        .join(Car, Car.id == Booking.car_id)
        .join(Vendor, Vendor.id == Booking.vendor_id)
        .join(PickupLocation, PickupLocation.id == Booking.pickup_location_id)
        .join(ReturnLocation, ReturnLocation.id == Booking.return_location_id)
        .join(Customer, Customer.id == Booking.customer_id)
    )


def car_brief(car: Car, *, with_plate: bool = False) -> CarBrief:
    return CarBrief(
        id=car.id,
        title=car.title,
        year=car.year,
        category=car.category,
        image=car.images[0] if car.images else None,
        photo_is_representative=car.photo_is_representative,
        plate_code=car.plate_code if with_plate else None,
    )


def _list_fields(row: Sequence[Any], viewer_role: str) -> dict[str, Any]:
    booking, car, vendor, pickup, dropoff, customer = row
    staff = viewer_role in (Role.VENDOR, Role.ADMIN)
    return {
        "id": booking.id,
        "reference": booking.reference,
        "status": booking.status,
        "car": car_brief(car, with_plate=staff),
        "vendor": VendorBrief(id=vendor.id, name=vendor.name, slug=vendor.slug, phone=vendor.phone),
        "customer": CustomerBrief(
            id=customer.id, full_name=customer.full_name, email=customer.email, phone=customer.phone
        )
        if staff
        else None,
        "pickup_at": booking.pickup_at,
        "return_at": booking.return_at,
        "pickup_location": location_out(pickup),
        "return_location": location_out(dropoff),
        "rental_days": booking.rental_days,
        "total_fils": booking.total_fils,
        "deposit_fils": booking.deposit_fils,
        "hold_expires_at": booking.hold_expires_at,
        "licence_status": booking.licence_status,
        "requires_licence_review": booking.requires_licence_review,
        "created_at": booking.created_at,
    }


def list_item(row: Sequence[Any], viewer_role: str) -> BookingListItem:
    return BookingListItem(**_list_fields(row, viewer_role))


async def fetch_rows(session: AsyncSession, stmt: BookingSelect) -> list[Row]:
    result = await session.execute(stmt)
    return [(row[0], row[1], row[2], row[3], row[4], row[5]) for row in result.all()]


async def booking_detail(
    session: AsyncSession, settings: Settings, booking: Booking, viewer: User, *, now: datetime
) -> BookingDetail:
    rows = await fetch_rows(session, list_query().where(Booking.id == booking.id))
    row = rows[0]
    car = row[1]
    staff = viewer.role in (Role.VENDOR, Role.ADMIN)

    deposit = await session.scalar(select(Deposit).where(Deposit.booking_id == booking.id))
    charges = list(
        (
            await session.scalars(
                select(BookingCharge)
                .where(BookingCharge.booking_id == booking.id)
                .order_by(BookingCharge.created_at)
            )
        ).all()
    )
    inspections = (
        await session.scalars(
            select(Inspection)
            .where(Inspection.booking_id == booking.id)
            .order_by(Inspection.recorded_at)
        )
    ).all()
    payments = (
        await session.scalars(
            select(Payment).where(Payment.booking_id == booking.id).order_by(Payment.created_at)
        )
    ).all()
    events = (
        await session.scalars(
            select(BookingEvent)
            .where(BookingEvent.booking_id == booking.id)
            .order_by(BookingEvent.created_at, BookingEvent.id)
        )
    ).all()
    review = await session.scalar(select(Review).where(Review.booking_id == booking.id))

    settlement: SettlementPreview | None = None
    if booking.status in (BookingStatus.PICKED_UP, BookingStatus.RETURNED):
        plan = plan_for(
            booking, deposit, [charge for charge in charges if charge.status == "active"]
        )
        settlement = SettlementPreview(
            authorized_fils=deposit.amount_fils if deposit else 0,
            deductions_fils=plan.deductions_fils,
            damage_waived_fils=plan.damage_waived_fils,
            capture_fils=plan.capture_fils,
            release_fils=plan.release_fils,
            outstanding_fils=plan.outstanding_fils,
            release_due_at=deposit.release_due_at if deposit else None,
        )

    licence = None
    if booking.status in (BookingStatus.PENDING, BookingStatus.CONFIRMED):
        result = await eligibility_for_rental(
            session,
            booking.customer_id,
            min_age=car.min_driver_age,
            pickup_at=booking.pickup_at,
            return_at=booking.return_at,
        )
        licence = eligibility_out(result) if result else None

    return BookingDetail(
        **_list_fields(row, viewer.role),
        insurance_plan=booking.insurance_plan,
        extras=list(booking.extras),
        quote=dict(booking.quote),
        subtotal_fils=booking.subtotal_fils,
        vat_fils=booking.vat_fils,
        commission_bps=booking.commission_bps if staff else None,
        confirmed_at=booking.confirmed_at,
        cancelled_at=booking.cancelled_at,
        cancelled_by=booking.cancelled_by,
        cancel_reason=booking.cancel_reason,
        cancellation_fee_fils=booking.cancellation_fee_fils,
        refund_fils=booking.refund_fils,
        picked_up_at=booking.picked_up_at,
        returned_at=booking.returned_at,
        settled_at=booking.settled_at,
        deposit=DepositOut(
            status=deposit.status,
            amount_fils=deposit.amount_fils,
            captured_fils=deposit.captured_fils,
            released_fils=deposit.released_fils,
            outstanding_fils=deposit.outstanding_fils,
            authorized_at=deposit.authorized_at,
            release_due_at=deposit.release_due_at,
            settled_at=deposit.settled_at,
            settled_by=deposit.settled_by,
        )
        if deposit
        else None,
        charges=[
            ChargeOut(
                id=charge.id,
                type=charge.type,
                description=charge.description,
                amount_fils=charge.amount_fils,
                vat_fils=charge.vat_fils,
                reference=charge.reference,
                incurred_at=charge.incurred_at,
                source=charge.source,
                status=charge.status,
                created_at=charge.created_at,
            )
            for charge in charges
        ],
        inspections=[
            InspectionOut(
                kind=inspection.kind,
                odometer_km=inspection.odometer_km,
                fuel_eighths=inspection.fuel_eighths,
                photos=list(inspection.photos),
                checklist=dict(inspection.checklist),
                notes=inspection.notes,
                agreement_accepted=inspection.agreement_accepted,
                agreement_signed_name=inspection.agreement_signed_name,
                recorded_at=inspection.recorded_at,
            )
            for inspection in inspections
        ],
        payments=[
            PaymentOut(
                id=payment.id,
                kind=payment.kind,
                provider=payment.provider,
                amount_fils=payment.amount_fils,
                status=payment.status,
                created_at=payment.created_at,
            )
            for payment in payments
        ],
        events=[
            EventOut(
                id=event.id,
                type=event.type,
                actor_role=event.actor_role,
                data=dict(event.data),
                created_at=event.created_at,
            )
            for event in events
        ],
        cancellation=cancellation_preview(booking, viewer, settings, now=now),
        settlement=settlement,
        licence_check=licence,
        review=ReviewBrief(
            rating=review.rating, comment=review.comment, created_at=review.created_at
        )
        if review
        else None,
        can_review=viewer.role == Role.CUSTOMER
        and review is None
        and booking.status in (BookingStatus.RETURNED, BookingStatus.SETTLED),
        damage_reports=await reports_for(session, booking.id) if staff else [],
    )
