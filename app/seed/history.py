"""About 18 months of rentals, written with bulk inserts.

The rows match what the live code writes: prices come from the same pricing engine, money moves
through the same ledger postings and the timeline uses the same event names. Dashboards, the
demand forecast and the ledger therefore work on this history like on real traffic.
"""

from __future__ import annotations

import math
import random
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import insert
from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.db import Base
from app.core.timeutil import dubai_date, dubai_midnight
from app.ml.demand import SEASONALITY_PRIOR
from app.modules.auth.models import User
from app.modules.bookings.models import Booking, BookingEvent
from app.modules.catalog import service as catalog
from app.modules.catalog.models import Car, CarBlock, Location
from app.modules.deposits.models import BookingCharge, Deposit, Inspection
from app.modules.deposits.policy import Reading, RentalTerms, return_charges
from app.modules.ledger import service as ledger
from app.modules.ledger.models import LedgerEntry, LedgerTransaction
from app.modules.payments.models import Payment
from app.modules.reviews.models import Review
from app.seed.data import REVIEW_COMMENTS, Event

HISTORY_DAYS = 548
FUTURE_DAYS = 60
CURRENT_RETURNED_DAYS = 4  # returns this recent are still waiting for deposit settlement
BASE_UTILISATION = {
    "economy": 0.62,
    "compact": 0.58,
    "suv": 0.55,
    "van": 0.45,
    "luxury": 0.40,
    "sports": 0.34,
}
MEAN_RENTAL_DAYS = {"economy": 5, "compact": 4, "suv": 4, "van": 4, "luxury": 3, "sports": 2}
PICKUP_HOURS = (9, 10, 11, 13, 15, 17, 19)


@dataclass
class World:
    settings: Settings
    rng: random.Random
    now: datetime
    locations: dict[int, Location]
    customers: list[User]
    vendor_staff: dict[uuid.UUID, User]
    commission_bps: dict[uuid.UUID, int]
    events: list[Event]
    references: set[str]
    reserved: dict[int, tuple[datetime, datetime]] = field(default_factory=dict)

    @property
    def today(self) -> date:
        return dubai_date(self.now)

    def reference(self) -> str:
        alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
        while True:
            ref = "SY-" + "".join(self.rng.choice(alphabet) for _ in range(6))
            if ref not in self.references:
                self.references.add(ref)
                return ref


@dataclass
class Rows:
    bookings: list[dict[str, Any]] = field(default_factory=list)
    blocks: list[dict[str, Any]] = field(default_factory=list)
    payments: list[dict[str, Any]] = field(default_factory=list)
    deposits: list[dict[str, Any]] = field(default_factory=list)
    inspections: list[dict[str, Any]] = field(default_factory=list)
    charges: list[dict[str, Any]] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)
    transactions: list[dict[str, Any]] = field(default_factory=list)
    entries: list[dict[str, Any]] = field(default_factory=list)
    reviews: list[dict[str, Any]] = field(default_factory=list)

    def event(
        self,
        booking_id: uuid.UUID,
        type_: str,
        at: datetime,
        *,
        actor: User | None = None,
        role: str | None = None,
        data: dict[str, Any] | None = None,
    ) -> None:
        self.events.append(
            {
                "booking_id": booking_id,
                "type": type_,
                "actor_role": actor.role if actor else role,
                "actor_id": actor.id if actor else None,
                "data": data or {},
                "created_at": at,
            }
        )

    def post(
        self,
        kind: str,
        booking_id: uuid.UUID,
        memo: str,
        postings: list[ledger.Posting],
        at: datetime,
    ) -> None:
        ledger.ensure_balanced(postings)
        tx_id = uuid.uuid4()
        self.transactions.append(
            {"id": tx_id, "kind": kind, "booking_id": booking_id, "memo": memo, "created_at": at}
        )
        self.entries.extend(
            {
                "transaction_id": tx_id,
                "account": posting.account,
                "vendor_id": posting.vendor_id,
                "amount_fils": posting.amount_fils,
                "created_at": at,
            }
            for posting in postings
            if posting.amount_fils
        )

    def payment(
        self,
        booking_id: uuid.UUID,
        kind: str,
        amount: int,
        status: str,
        at: datetime,
        parent: uuid.UUID | None = None,
        ref: str | None = None,
    ) -> uuid.UUID:
        payment_id = uuid.uuid4()
        self.payments.append(
            {
                "id": payment_id,
                "booking_id": booking_id,
                "kind": kind,
                "provider": "mock",
                "provider_ref": ref or f"mock_pi_{uuid.uuid4().hex[:20]}",
                "amount_fils": amount,
                "status": status,
                "parent_id": parent,
                "created_at": at,
            }
        )
        return payment_id


def _utilisation(world: World, car: Car, day: date) -> float:
    value = BASE_UTILISATION[car.category] * SEASONALITY_PRIOR[day.month]
    for event in world.events:
        applies = event.categories is None or car.category in event.categories
        if applies and event.starts_on <= day <= event.ends_on:
            value *= 1 + event.uplift_bps / 10_000
    return min(0.95, value)


def _rental_days(world: World, car: Car) -> int:
    rng = world.rng
    if car.category in ("economy", "compact") and rng.random() < 0.06:
        return rng.randint(26, 31)  # monthly rentals
    if rng.random() < 0.08:
        return rng.randint(7, 10)  # weekly rentals
    mean = MEAN_RENTAL_DAYS[car.category]
    return max(1, min(14, round(rng.lognormvariate(math.log(mean), 0.45))))


def _on_books_probability(days_ahead: float) -> float:
    """Future rentals are booked gradually: most of next week is sold, a third of week eight."""
    return max(0.25, 0.92 - days_ahead * 0.011)


def plan_car_timeline(world: World, car: Car) -> list[tuple[datetime, datetime]]:
    """Back-to-back rentals for one car with demand-driven gaps; never overlapping, always
    leaving the cleaning buffer between a return and the next pickup."""
    rng = world.rng
    buffer = timedelta(minutes=world.settings.cleaning_buffer_minutes)
    start_day = world.today - timedelta(days=HISTORY_DAYS) + timedelta(days=rng.randint(0, 6))
    end = dubai_midnight(world.today + timedelta(days=FUTURE_DAYS))
    cursor = dubai_midnight(start_day) + timedelta(hours=9)
    reserved = world.reserved.get(car.id)
    timeline: list[tuple[datetime, datetime]] = []
    while cursor < end:
        day = dubai_date(cursor)
        utilisation = _utilisation(world, car, day)
        mean_days = MEAN_RENTAL_DAYS[car.category]
        gap = rng.expovariate(utilisation / (mean_days * (1 - utilisation)))
        pickup_day = day + timedelta(days=int(gap))
        pickup = dubai_midnight(pickup_day) + timedelta(hours=rng.choice(PICKUP_HOURS))
        if pickup < cursor:
            pickup += timedelta(days=1)
        days = _rental_days(world, car)
        return_at = pickup + timedelta(days=days)
        cursor = return_at + buffer
        if pickup >= end:
            break
        if reserved and pickup < reserved[1] and return_at + buffer > reserved[0]:
            continue
        if pickup > world.now:
            ahead = (pickup - world.now).total_seconds() / 86_400
            if rng.random() > _on_books_probability(ahead):
                continue
        timeline.append((pickup, return_at))
    return timeline


def _status_for(world: World, pickup: datetime, return_at: datetime) -> str:
    rng = world.rng
    now = world.now
    if pickup > now:
        return "confirmed"
    if return_at > now:
        return "picked_up"
    if return_at > now - timedelta(days=CURRENT_RETURNED_DAYS):
        return "returned"
    roll = rng.random()
    if roll < 0.035:
        return "cancelled"
    if roll < 0.05:
        return "expired"
    return "settled"


def _extras(rng: random.Random) -> list[tuple[str, int]]:
    extras: list[tuple[str, int]] = []
    if rng.random() < 0.12:
        extras.append(("child_seat", rng.choice((1, 1, 2))))
    if rng.random() < 0.10:
        extras.append(("additional_driver", 1))
    if rng.random() < 0.04:
        extras.append(("gps", 1))
    return extras


def _locations(world: World, car: Car) -> tuple[Location, Location]:
    rng = world.rng
    home = world.locations[car.location_id]
    if rng.random() < 0.8:
        pickup = home
    else:
        pickup = rng.choice([loc for loc in world.locations.values() if loc.id != home.id])
    dropoff = pickup if rng.random() < 0.85 else home
    return pickup, dropoff


def add_rental(
    world: World,
    rows: Rows,
    car: Car,
    customer: User,
    pickup_at: datetime,
    return_at: datetime,
    status: str,
    odometer: dict[int, int],
) -> dict[str, Any]:
    """Writes one rental in `status` with everything the live flow would have produced."""
    rng = world.rng
    settings = world.settings
    staff = world.vendor_staff[car.vendor_id]
    window = catalog.make_window(
        pickup_at, return_at, settings, now=pickup_at - timedelta(days=7), enforce_lead_time=False
    )
    pickup_loc, dropoff = _locations(world, car)
    delivery, collection = catalog.transfer_fees(
        world.locations[car.location_id], pickup_loc, dropoff
    )
    plan = "full" if rng.random() < 0.35 else "standard"
    extras = _extras(rng)
    quote, rates = catalog.price_car(
        car,
        window,
        {},
        insurance_plan=plan,
        extras=extras,
        delivery_fils=delivery,
        collection_fils=collection,
    )
    quote_json = catalog.quote_out(
        car,
        window,
        quote,
        rates,
        pickup=pickup_loc,
        dropoff=dropoff,
        insurance_plan=plan,
        available=True,
        settings=settings,
    ).model_dump(mode="json", by_alias=True)

    lead = timedelta(hours=min(24 * 45, max(3.0, rng.lognormvariate(math.log(96), 1.0))))
    created_at = min(pickup_at - lead, world.now - timedelta(minutes=rng.randint(5, 600)))
    confirmed_at = created_at + timedelta(minutes=rng.randint(2, 9))
    booking_id = uuid.uuid4()
    commission = world.commission_bps[car.vendor_id]
    booking: dict[str, Any] = {
        "id": booking_id,
        "reference": world.reference(),
        "customer_id": customer.id,
        "car_id": car.id,
        "vendor_id": car.vendor_id,
        "pickup_location_id": pickup_loc.id,
        "return_location_id": dropoff.id,
        "pickup_at": window.pickup_at,
        "return_at": window.return_at,
        "status": status,
        "hold_expires_at": None,
        "insurance_plan": plan,
        "extras": [{"code": code, "quantity": qty} for code, qty in extras],
        "quote": quote_json,
        "rental_days": quote.rental_days,
        "subtotal_fils": quote.subtotal_fils,
        "vat_fils": quote.vat_fils,
        "total_fils": quote.total_fils,
        "deposit_fils": car.deposit_fils,
        "commission_bps": commission,
        "licence_status": "verified",
        "requires_licence_review": False,
        "confirmed_at": confirmed_at,
        "cancelled_at": None,
        "cancelled_by": None,
        "cancel_reason": None,
        "cancellation_fee_fils": None,
        "refund_fils": None,
        "picked_up_at": None,
        "returned_at": None,
        "settled_at": None,
        "created_at": created_at,
        "updated_at": created_at,
    }
    rows.bookings.append(booking)
    block_end = window.block_end(settings)
    rows.blocks.append(
        {
            "id": uuid.uuid4(),
            "car_id": car.id,
            "kind": "booking",
            "booking_id": booking_id,
            "period": Range(window.pickup_at, block_end, bounds="[)"),
            "status": "released" if status in ("cancelled", "expired") else "booked",
            "created_by": customer.id,
            "created_at": created_at,
        }
    )
    hold_expires = created_at + timedelta(minutes=settings.hold_minutes)
    rows.event(
        booking_id,
        "hold_created",
        created_at,
        actor=customer,
        data={"holdExpiresAt": hold_expires.isoformat(), "totalFils": quote.total_fils},
    )
    if status == "expired":
        booking.update(confirmed_at=None, commission_bps=None, hold_expires_at=hold_expires)
        booking["updated_at"] = hold_expires
        rows.event(booking_id, "hold_expired", hold_expires, role="system")
        return booking

    # Payment: rental captured, deposit authorised (held on the card).
    charge_id = rows.payment(booking_id, "charge", quote.total_fils, "succeeded", confirmed_at)
    auth_id = rows.payment(
        booking_id, "authorization", car.deposit_fils, "requires_capture", confirmed_at
    )
    deposit: dict[str, Any] = {
        "id": uuid.uuid4(),
        "booking_id": booking_id,
        "amount_fils": car.deposit_fils,
        "status": "authorized",
        "captured_fils": 0,
        "released_fils": 0,
        "outstanding_fils": 0,
        "authorization_payment_id": auth_id,
        "authorized_at": confirmed_at,
        "release_due_at": None,
        "settled_at": None,
        "settled_by": None,
        "created_at": confirmed_at,
    }
    rows.deposits.append(deposit)
    rows.post(
        "rental_payment",
        booking_id,
        f"Rental {booking['reference']}",
        ledger.rental_payment_postings(
            total_fils=quote.total_fils,
            subtotal_fils=quote.subtotal_fils,
            vat_fils=quote.vat_fils,
            commission_bps=commission,
            vendor_id=car.vendor_id,
        ),
        confirmed_at,
    )
    rows.event(
        booking_id,
        "payment_captured",
        confirmed_at,
        actor=customer,
        data={"amountFils": quote.total_fils},
    )
    rows.event(
        booking_id,
        "deposit_authorized",
        confirmed_at,
        actor=customer,
        data={"amountFils": car.deposit_fils},
    )
    rows.event(booking_id, "confirmed", confirmed_at, actor=customer)
    booking["updated_at"] = confirmed_at

    if status == "cancelled":
        cancelled_at = confirmed_at + (pickup_at - confirmed_at) * rng.uniform(0.1, 0.6)
        booking.update(
            cancelled_at=cancelled_at,
            cancelled_by="customer",
            cancel_reason=rng.choice(["Change of travel plans", "Flight rescheduled", None]),
            cancellation_fee_fils=0,
            refund_fils=quote.total_fils,
            updated_at=cancelled_at,
        )
        rows.payment(
            booking_id, "refund", quote.total_fils, "succeeded", cancelled_at, parent=charge_id
        )
        rows.post(
            "cancellation_refund",
            booking_id,
            f"Refund {booking['reference']}",
            ledger.refund_postings(
                refund_fils=quote.total_fils,
                subtotal_fils=quote.subtotal_fils,
                vat_fils=quote.vat_fils,
                commission_bps=commission,
                vendor_id=car.vendor_id,
            ),
            cancelled_at,
        )
        rows.payment(
            booking_id, "release", car.deposit_fils, "released", cancelled_at, parent=auth_id
        )
        deposit.update(
            status="voided",
            released_fils=car.deposit_fils,
            settled_at=cancelled_at,
            settled_by="customer",
        )
        rows.event(
            booking_id,
            "deposit_voided",
            cancelled_at,
            actor=customer,
            data={"amountFils": car.deposit_fils},
        )
        rows.event(
            booking_id,
            "cancelled",
            cancelled_at,
            actor=customer,
            data={"feeFils": 0, "refundFils": quote.total_fils, "reason": booking["cancel_reason"]},
        )
        return booking

    if status == "confirmed":
        return booking

    # Pickup
    # Every timestamp of the past timeline is clamped to before "now": history never runs ahead.
    picked_up_at = min(
        pickup_at + timedelta(minutes=rng.randint(-20, 45)),
        world.now - timedelta(minutes=rng.randint(5, 15)),
    )
    start_km = odometer[car.id]
    booking.update(picked_up_at=picked_up_at, updated_at=picked_up_at)
    rows.inspections.append(
        {
            "id": uuid.uuid4(),
            "booking_id": booking_id,
            "kind": "pickup",
            "odometer_km": start_km,
            "fuel_eighths": 8,
            "photos": [],
            "checklist": {"exterior": True, "interior": True, "documents": True},
            "notes": None,
            "agreement_accepted": True,
            "agreement_signed_name": customer.full_name,
            "recorded_by": staff.id,
            "recorded_at": picked_up_at,
        }
    )
    rows.event(
        booking_id,
        "picked_up",
        picked_up_at,
        actor=staff,
        data={"odometerKm": start_km, "fuelEighths": 8},
    )
    if status == "picked_up":
        return booking

    # Return
    returned_at = min(
        return_at + timedelta(minutes=rng.randint(-120, 25)),
        world.now - timedelta(minutes=rng.randint(30, 45)),
    )
    km_per_day = rng.uniform(40, 190) if rng.random() < 0.93 else rng.uniform(260, 320)
    end_km = start_km + int(km_per_day * quote.rental_days)
    odometer[car.id] = end_km
    fuel = 8 if rng.random() < 0.9 else rng.choice((5, 6, 7))
    booking.update(returned_at=returned_at, updated_at=returned_at)
    rows.inspections.append(
        {
            "id": uuid.uuid4(),
            "booking_id": booking_id,
            "kind": "return",
            "odometer_km": end_km,
            "fuel_eighths": fuel,
            "photos": [],
            "checklist": {"exterior": True, "interior": True, "documents": True},
            "notes": None,
            "agreement_accepted": False,
            "agreement_signed_name": None,
            "recorded_by": staff.id,
            "recorded_at": returned_at,
        }
    )
    drafts = return_charges(
        RentalTerms(
            rental_days=quote.rental_days,
            included_km_per_day=car.included_km_per_day,
            extra_km_fee_fils=car.extra_km_fee_fils,
            refuel_fee_per_eighth_fils=car.refuel_fee_per_eighth_fils,
            daily_rate_fils=car.daily_rate_fils,
            insurance_plan=plan,
            excess_fils=car.excess_fils,
        ),
        Reading(start_km, 8),
        Reading(end_km, fuel),
        window.return_at,
        returned_at,
    )
    charges: list[tuple[str, str, int, int, str]] = [
        (d.type, d.description, d.amount_fils, d.vat_fils, "auto") for d in drafts
    ]
    rows.event(
        booking_id,
        "returned",
        returned_at,
        actor=staff,
        data={
            "odometerKm": end_km,
            "fuelEighths": fuel,
            "autoChargesFils": sum(d.amount_fils for d in drafts),
        },
    )
    if rng.random() < 0.38:
        crossings = rng.randint(2, 3 * quote.rental_days + 2)
        charges.append(
            ("salik", f"Salik tolls ({crossings} crossings)", crossings * 400, 0, "vendor")
        )
    if rng.random() < 0.04:
        fine = rng.choice((30_000, 60_000, 100_000))
        charges.append(
            ("fine", "Speeding fine, Sheikh Zayed Road (Dubai Police)", fine, 0, "vendor")
        )
    for type_, description, amount, vat, source in charges:
        rows.charges.append(
            {
                "id": uuid.uuid4(),
                "booking_id": booking_id,
                "type": type_,
                "description": description,
                "amount_fils": amount,
                "vat_fils": vat,
                "reference": f"{type_.upper()[:3]}-{rng.randint(10_000_000, 99_999_999)}"
                if source == "vendor"
                else None,
                "incurred_at": returned_at - timedelta(hours=rng.randint(2, 30))
                if source == "vendor"
                else returned_at,
                "source": source,
                "status": "active",
                "created_by": staff.id,
                "created_at": min(
                    returned_at + timedelta(minutes=rng.randint(5, 600)),
                    world.now - timedelta(minutes=rng.randint(1, 20)),
                ),
            }
        )
        rows.event(
            booking_id,
            "charge_added",
            returned_at,
            actor=staff,
            data={"type": type_, "amountFils": amount, "description": description},
        )
    release_due = returned_at + timedelta(days=settings.deposit_release_days)
    deposit["release_due_at"] = release_due
    if status == "returned":
        return booking

    # Settlement: capture the deductions from the hold, release the rest.
    by_vendor = rng.random() < 0.85
    settled_at = returned_at + timedelta(hours=rng.randint(20, 120)) if by_vendor else release_due
    # A deposit whose automatic release is still ahead was settled by the vendor instead.
    settled_at = min(settled_at, world.now - timedelta(minutes=rng.randint(30, 600)))
    total_charges = sum(item[2] for item in charges)
    vat_charges = sum(item[3] for item in charges)
    capture = min(total_charges, car.deposit_fils)
    release = car.deposit_fils - capture
    if capture:
        rows.payment(booking_id, "capture", capture, "succeeded", settled_at, parent=auth_id)
        rows.post(
            "deposit_deductions",
            booking_id,
            f"Deductions {booking['reference']}",
            ledger.deduction_postings(
                collected_fils=capture, vat_fils=min(capture, vat_charges), vendor_id=car.vendor_id
            ),
            settled_at,
        )
        rows.event(
            booking_id,
            "deposit_captured",
            settled_at,
            actor=staff if by_vendor else None,
            role=None if by_vendor else "system",
            data={"amountFils": capture},
        )
    if release:
        rows.payment(booking_id, "release", release, "released", settled_at, parent=auth_id)
        rows.event(
            booking_id,
            "deposit_released",
            settled_at,
            actor=staff if by_vendor else None,
            role=None if by_vendor else "system",
            data={"amountFils": release},
        )
    mode = "vendor" if by_vendor else "system"
    rows.event(
        booking_id,
        "settled",
        settled_at,
        actor=staff if by_vendor else None,
        role=None if by_vendor else "system",
        data={
            "capturedFils": capture,
            "releasedFils": release,
            "outstandingFils": 0,
            "damageWaivedFils": 0,
            "mode": mode,
        },
    )
    deposit.update(
        status="released" if capture == 0 else "partially_captured",
        captured_fils=capture,
        released_fils=release,
        settled_at=settled_at,
        settled_by=mode,
    )
    booking.update(settled_at=settled_at, updated_at=settled_at)
    if rng.random() < 0.45:
        rating = rng.choices((5, 4, 3, 2), weights=(62, 28, 7, 3))[0]
        rows.reviews.append(
            {
                "id": uuid.uuid4(),
                "booking_id": booking_id,
                "car_id": car.id,
                "vendor_id": car.vendor_id,
                "user_id": customer.id,
                "rating": rating,
                "comment": rng.choice(REVIEW_COMMENTS[rating]) if rng.random() < 0.8 else None,
                "created_at": returned_at + timedelta(hours=rng.randint(3, 72)),
            }
        )
    return booking


def generate(
    world: World,
    cars: list[Car],
    odometer: dict[int, int],
    pick_customer: Callable[[str, datetime, datetime], User],
) -> Rows:
    rows = Rows()
    for car in cars:
        for pickup_at, return_at in plan_car_timeline(world, car):
            status = _status_for(world, pickup_at, return_at)
            customer = pick_customer(status, pickup_at, return_at)
            add_rental(world, rows, car, customer, pickup_at, return_at, status, odometer)
    return rows


async def _bulk(session: AsyncSession, model: type[Base], rows: list[dict[str, Any]]) -> None:
    for start in range(0, len(rows), 2_000):
        await session.execute(insert(model), rows[start : start + 2_000])


async def write(session: AsyncSession, rows: Rows) -> None:
    await _bulk(session, Booking, rows.bookings)
    await _bulk(session, CarBlock, rows.blocks)
    await _bulk(session, Payment, rows.payments)
    await _bulk(session, Deposit, rows.deposits)
    await _bulk(session, Inspection, rows.inspections)
    await _bulk(session, BookingCharge, rows.charges)
    await _bulk(session, BookingEvent, rows.events)
    await _bulk(session, LedgerTransaction, rows.transactions)
    await _bulk(session, LedgerEntry, rows.entries)
    await _bulk(session, Review, rows.reviews)
