"""Today's demo situations, created through the real services with a moving clock.

Each scenario books, pays, picks up, returns, charges and settles exactly like the API does,
so the timelines, deposits, ledger entries and AI damage suggestions are the genuine output of
the application code, not hand-made rows.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.client import ClaudeVision
from app.ai.images import normalize_upload, sample_damage_pair
from app.core.config import Settings
from app.core.timeutil import dubai_date, dubai_midnight
from app.modules.auth.models import User
from app.modules.bookings import service as bookings
from app.modules.bookings.models import Booking
from app.modules.bookings.schemas import BookingCreateIn
from app.modules.catalog.models import Car, Location
from app.modules.catalog.schemas import ExtraIn
from app.modules.damage import service as damage
from app.modules.damage.schemas import DamageCheckIn
from app.modules.deposits import service as deposits
from app.modules.deposits.schemas import ChargeIn, PickupIn, ReturnIn
from app.modules.payments.gateway import MockGateway
from app.modules.reviews.models import Review
from app.modules.uploads.models import Upload

# Showcase cars are kept free of generated history around today; see runner.RESERVED.
SHOWCASE_MODELS = (
    "Sunny",
    "Camry",
    "Model 3",
    "Patrol",
    "Wrangler Rubicon",
    "911 Carrera S",
    "Range Rover Sport",
    "Mustang GT Convertible",
)


@dataclass
class Showcase:
    session: AsyncSession
    settings: Settings
    now: datetime
    cars: dict[str, Car]  # by model, demo vendor's fleet
    locations: dict[int, Location]
    staff: User  # the demo vendor's user
    demo: User  # the demo customer
    others: list[User]

    def __post_init__(self) -> None:
        self.gateway = MockGateway()
        self.vision = ClaudeVision(
            self.settings
        )  # never called: the damage check runs in demo mode
        self.cars_by_id = {car.id: car for car in self.cars.values()}

    def day(self, offset: int, hour: int, minute: int = 0) -> datetime:
        """`offset` days from today (Dubai), at hour:minute Dubai time."""
        start = dubai_midnight(dubai_date(self.now) + timedelta(days=offset))
        return start + timedelta(hours=hour, minutes=minute)

    async def book(
        self,
        model: str,
        customer: User,
        pickup_at: datetime,
        days: int,
        *,
        booked_at: datetime,
        pickup: str | None = None,
        plan: str = "standard",
        extras: tuple[tuple[str, int], ...] = (),
    ) -> Booking:
        car = self.cars[model]
        home = self.locations[car.location_id].code
        body = BookingCreateIn.model_validate(
            {
                "carId": car.id,
                "pickupLocation": pickup or home,
                "returnLocation": None,
                "pickupAt": pickup_at,
                "returnAt": pickup_at + timedelta(days=days),
                "insurancePlan": plan,
                "extras": [ExtraIn.model_validate({"code": c, "quantity": q}) for c, q in extras],
            }
        )
        booking = await bookings.create_hold(
            self.session, self.settings, customer, body, now=booked_at
        )
        await bookings.pay(
            self.session,
            self.settings,
            self.gateway,
            customer,
            booking.id,
            payment_method="pm_card_visa",
            idempotency_key=f"seed-{booking.id}",
            now=booked_at + timedelta(minutes=3),
        )
        return booking

    async def pick_up(
        self, booking: Booking, customer: User, at: datetime, photos: list[str] | None = None
    ) -> int:
        car = self.cars_by_id[booking.car_id]
        odometer = car.odometer_km + 12
        await deposits.record_pickup(
            self.session,
            self.staff,
            booking.id,
            PickupIn(
                odometer_km=odometer,
                fuel_eighths=8,
                photos=photos or [],
                checklist={"exterior": True, "interior": True, "documents": True},
                agreement_accepted=True,
                signed_name=customer.full_name,
                licence_verified=True,
            ),
            now=at,
        )
        return odometer

    async def give_back(
        self,
        booking: Booking,
        at: datetime,
        odometer: int,
        fuel: int = 8,
        photos: list[str] | None = None,
    ) -> None:
        await deposits.record_return(
            self.session,
            self.settings,
            self.staff,
            booking.id,
            ReturnIn(
                odometer_km=odometer,
                fuel_eighths=fuel,
                photos=photos or [],
                checklist={"exterior": True, "interior": True, "documents": True},
                returned_at=at,
            ),
            now=at + timedelta(minutes=4),
        )

    async def charge(
        self, booking: Booking, type_: str, text: str, fils: int, ref: str, at: datetime
    ) -> None:
        await deposits.add_charge(
            self.session,
            self.staff,
            booking.id,
            ChargeIn.model_validate(
                {
                    "type": type_,
                    "description": text,
                    "amountFils": fils,
                    "reference": ref,
                    "incurredAt": at - timedelta(days=1),
                }
            ),
            now=at,
        )

    async def upload(self, data: bytes) -> str:
        jpeg, width, height = normalize_upload(data)
        upload = Upload(
            owner_id=self.staff.id,
            kind="inspection_photo",
            content_type="image/jpeg",
            size_bytes=len(jpeg),
            width=width,
            height=height,
            data=jpeg,
        )
        self.session.add(upload)
        await self.session.flush()
        return f"/api/uploads/{upload.id}"

    async def run(self) -> dict[str, str]:
        session, demo, others = self.session, self.demo, self.others
        out: dict[str, str] = {}

        # 1. Demo customer: upcoming airport delivery in 6 days, still free to cancel.
        upcoming = await self.book(
            "Camry",
            demo,
            self.day(6, 10),
            4,
            booked_at=self.day(-2, 21, 14),
            pickup="DXB_T3",
            plan="full",
            extras=(("child_seat", 1),),
        )
        out["upcoming"] = upcoming.reference

        # 2. Demo customer: on the road right now in a Tesla, back in two days.
        active = await self.book("Model 3", demo, self.day(-2, 10), 4, booked_at=self.day(-9, 19))
        await self.pick_up(active, demo, self.day(-2, 10, 12))
        out["active"] = active.reference

        # 3. Demo customer: returned three days ago, deposit waiting for release.
        returned = await self.book(
            "Range Rover Sport", demo, self.day(-6, 11), 3, booked_at=self.day(-20, 9)
        )
        start = await self.pick_up(returned, demo, self.day(-6, 11, 5))
        await self.give_back(returned, self.day(-3, 10, 40), start + 412)
        out["returned"] = returned.reference

        # 4. Demo customer: Porsche weekend, settled with Salik and a fine taken from the hold.
        porsche = await self.book(
            "911 Carrera S", demo, self.day(-12, 9), 2, booked_at=self.day(-30, 13), plan="full"
        )
        start = await self.pick_up(porsche, demo, self.day(-12, 9, 20))
        await self.give_back(porsche, self.day(-10, 9, 5), start + 486)
        await self.charge(
            porsche, "salik", "Salik tolls (9 crossings)", 3_600, "SLK-48213977", self.day(-9, 12)
        )
        await self.charge(
            porsche,
            "fine",
            "Speeding fine, Sheikh Mohammed Bin Zayed Rd (Dubai Police)",
            60_000,
            "DXP-2026-771045",
            self.day(-8, 16),
        )
        await deposits.settle(
            session,
            self.settings,
            self.gateway,
            porsche.id,
            actor=self.staff,
            now=self.day(-7, 11),
        )
        session.add(
            Review(
                booking_id=porsche.id,
                car_id=porsche.car_id,
                vendor_id=porsche.vendor_id,
                user_id=demo.id,
                rating=5,
                comment="Unforgettable weekend drive to Jebel Jais. Charges were itemised clearly.",
                created_at=self.day(-9, 20),
            )
        )
        out["settled"] = porsche.reference

        # 5. Demo customer: cancelled the day before pickup, so one day was kept as the fee.
        late = await self.book(
            "Mustang GT Convertible", demo, self.day(-3, 16), 3, booked_at=self.day(-15, 10)
        )
        await bookings.cancel(
            session,
            self.settings,
            self.gateway,
            demo,
            late.id,
            reason="Flight moved to next week",
            now=self.day(-4, 18),
        )
        out["cancelled"] = late.reference

        # 6. Vendor: pickup later today, customer licence still to be checked at the desk.
        soonest = (self.now + timedelta(hours=3)).replace(minute=0, second=0, microsecond=0)
        today_pickup = await self.book(
            "Sunny", others[0], max(self.day(0, 18), soonest), 3, booked_at=self.day(-1, 9, 30)
        )
        out["pickup_today"] = today_pickup.reference

        # 7. Vendor: Wrangler due back tonight.
        due = await self.book(
            "Wrangler Rubicon", others[1], self.day(-3, 20), 3, booked_at=self.day(-11, 8)
        )
        await self.pick_up(due, others[1], self.day(-3, 20, 15))
        out["return_today"] = due.reference

        # 8. Vendor: Patrol returned yesterday over the km allowance, a quarter tank short,
        #    with Salik tolls and two AI damage suggestions waiting for review.
        pickup_photo, return_photo = sample_damage_pair()
        pickup_url = await self.upload(pickup_photo)
        return_url = await self.upload(return_photo)
        patrol = await self.book(
            "Patrol", others[2], self.day(-6, 9), 5, booked_at=self.day(-18, 15)
        )
        start = await self.pick_up(patrol, others[2], self.day(-6, 9, 10), [pickup_url])
        await self.give_back(
            patrol, self.day(-1, 8, 50), start + 1_420, fuel=6, photos=[return_url]
        )
        await self.charge(
            patrol, "salik", "Salik tolls (7 crossings)", 2_800, "SLK-48219905", self.day(-1, 10)
        )
        await damage.run_check(
            session,
            self.vision,
            self.staff,
            patrol.id,
            DamageCheckIn(
                pickup_upload_id=uuid.UUID(pickup_url.rsplit("/", 1)[1]),
                return_upload_id=uuid.UUID(return_url.rsplit("/", 1)[1]),
                angle="rear-left",
                demo=True,
            ),
            now=self.day(-1, 9, 5),
        )
        out["needs_review"] = patrol.reference
        await session.flush()
        return out
