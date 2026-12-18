"""Seeds an empty database with a believable marketplace (runs once, on first startup).

Order: reference data -> companies, people and cars -> ~18 months of generated history
(bulk inserts) -> today's showcase situations (through the real services) -> ratings ->
dynamic-pricing suggestions. Everything happens in one transaction: a failure leaves the
database empty, and the next start tries again.
"""

from __future__ import annotations

import random
import time
import uuid
from datetime import datetime, timedelta

import structlog
from sqlalchemy import func, insert, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.db import Database
from app.core.money import apply_bps
from app.core.security import hash_password
from app.core.timeutil import dubai_date, utcnow
from app.modules.admin.models import PlatformSetting
from app.modules.admin.service import COMMISSION_KEY
from app.modules.auth.models import User
from app.modules.auth.service import slugify
from app.modules.bookings.models import Booking
from app.modules.catalog.defaults import (
    CATEGORY_DEFAULTS,
    CEILING_BPS,
    FLOOR_BPS,
    MONTHLY_FACTOR,
    WEEKLY_FACTOR,
)
from app.modules.catalog.models import Car, Location, Vendor
from app.modules.dynamic_pricing import service as pricing
from app.modules.dynamic_pricing.models import MarketEvent, PricingSuggestion
from app.modules.licence.models import LicenceCountryRule
from app.modules.licence.schemas import LicenceIn
from app.modules.licence.service import SAMPLE_FIELDS, save_licence
from app.seed import history
from app.seed.data import (
    CARS,
    COUNTRY_RULES,
    DEMO_ADMIN,
    DEMO_CUSTOMER,
    DEMO_PASSWORD,
    FIRST_NAMES,
    LAST_NAMES,
    LOCATIONS,
    MARKET_EVENTS,
    VENDORS,
    CarSeed,
)
from app.seed.showcase import SHOWCASE_MODELS, Showcase

log = structlog.get_logger(__name__)

SEED_LOCK_KEY = 7_272_728
RANDOM_SEED = 2026
CUSTOMERS = 90
SHOWCASE_WINDOW = (timedelta(days=14), timedelta(days=21))

_TRANSMISSION_AR = {"automatic": "أوتوماتيك", "manual": "يدوي"}
_FUEL_AR = {"petrol": "بنزين", "diesel": "ديزل", "hybrid": "هجين", "electric": "كهربائية"}


async def seed_if_empty(db: Database, settings: Settings) -> bool:
    """Seeds once. An advisory lock keeps two starting instances from seeding twice."""
    async with db.sessionmaker() as session:
        await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": SEED_LOCK_KEY})
        if await session.scalar(select(User.id).limit(1)) is not None:
            return False
        started = time.perf_counter()
        summary = await seed(session, settings, now=utcnow())
        await session.commit()
    log.info("demo_data_seeded", seconds=round(time.perf_counter() - started, 1), **summary)
    return True


def _describe(seed: CarSeed) -> tuple[str, str]:
    en = (
        f"{seed.year} {seed.make} {seed.model} in {seed.color.lower()}: {seed.seats} seats, "
        f"{seed.transmission}, {seed.fuel}. Free cancellation up to 48 hours before pickup."
    )
    ar = (
        f"{seed.make} {seed.model} موديل {seed.year}: {seed.seats} مقاعد، ناقل حركة "
        f"{_TRANSMISSION_AR[seed.transmission]}، {_FUEL_AR[seed.fuel]}. "
        "إلغاء مجاني حتى 48 ساعة قبل الاستلام."
    )
    return en, ar


def _car(seed: CarSeed, vendor: Vendor, location: Location, rng: random.Random) -> Car:
    defaults = CATEGORY_DEFAULTS[seed.category]
    daily = seed.daily_aed * 100
    description_en, description_ar = _describe(seed)
    prefix = "SHJ" if location.emirate == "Sharjah" else "DXB"
    return Car(
        vendor_id=vendor.id,
        location_id=location.id,
        make=seed.make,
        model=seed.model,
        year=seed.year,
        category=seed.category,
        seats=seed.seats,
        doors=seed.doors,
        transmission=seed.transmission,
        fuel=seed.fuel,
        color=seed.color,
        plate_code=f"{prefix} {rng.choice('ABCDEHIJKLMNOPRSTUVWXZ')} {rng.randint(10_000, 99_999)}",
        daily_rate_fils=daily,
        weekly_rate_fils=daily * WEEKLY_FACTOR,
        monthly_rate_fils=daily * MONTHLY_FACTOR,
        price_floor_fils=apply_bps(daily, FLOOR_BPS),
        price_ceiling_fils=apply_bps(daily, CEILING_BPS),
        deposit_fils=defaults.deposit_fils,
        excess_fils=defaults.excess_fils,
        full_cdw_daily_fils=defaults.full_cdw_daily_fils,
        included_km_per_day=200 if seed.category == "sports" else 250,
        extra_km_fee_fils=defaults.extra_km_fee_fils,
        refuel_fee_per_eighth_fils=defaults.refuel_fee_per_eighth_fils,
        min_driver_age=defaults.min_driver_age,
        features=list(seed.features),
        images=list(seed.photos),
        photo_is_representative=seed.representative,
        description_en=description_en,
        description_ar=description_ar,
        status=seed.status,
        odometer_km=rng.randint(4_000, 38_000),
    )


async def seed(session: AsyncSession, settings: Settings, *, now: datetime) -> dict[str, int]:
    rng = random.Random(RANDOM_SEED)
    password_hash = hash_password(DEMO_PASSWORD)
    founded = now - timedelta(days=history.HISTORY_DAYS + 30)

    # Reference data
    await session.execute(insert(Location), LOCATIONS)
    await session.execute(insert(LicenceCountryRule), COUNTRY_RULES)
    session.add(PlatformSetting(key=COMMISSION_KEY, value=settings.default_commission_bps))
    session.add_all(
        MarketEvent(
            name_en=event.name_en,
            name_ar=event.name_ar,
            starts_on=event.starts_on,
            ends_on=event.ends_on,
            uplift_bps=event.uplift_bps,
            categories=event.categories,
        )
        for event in MARKET_EVENTS
    )
    locations = {loc.id: loc for loc in await session.scalars(select(Location))}
    by_code = {loc.code: loc for loc in locations.values()}

    # Companies and their staff
    vendors: dict[str, Vendor] = {}
    for item in VENDORS:
        vendors[item.key] = Vendor(
            name=item.name,
            slug=slugify(item.name),
            status=item.status,
            tagline=item.tagline,
            phone=item.phone,
            email=item.email,
            brand_color=item.brand_color,
            trade_licence_no=item.trade_licence_no,
            approved_at=founded if item.status == "approved" else None,
            created_at=founded if item.status == "approved" else now - timedelta(days=2),
        )
    session.add_all(vendors.values())
    await session.flush()
    staff: dict[uuid.UUID, User] = {}
    for item in VENDORS:
        user = User(
            email=item.email,
            password_hash=password_hash,
            full_name=item.owner_name,
            phone=item.phone,
            role="vendor",
            vendor_id=vendors[item.key].id,
            created_at=vendors[item.key].created_at,
        )
        session.add(user)
        staff[vendors[item.key].id] = user
    session.add(
        User(
            email=DEMO_ADMIN,
            password_hash=password_hash,
            full_name="Nadia Rahman",
            role="admin",
            created_at=founded,
        )
    )
    demo = User(
        email=DEMO_CUSTOMER,
        password_hash=password_hash,
        full_name="Alex Sample",
        phone="+971 50 555 0199",
        role="customer",
        created_at=founded + timedelta(days=40),
    )
    customers: list[User] = []
    for i in range(CUSTOMERS):
        first = FIRST_NAMES[i % len(FIRST_NAMES)]
        last = LAST_NAMES[(i * 7 + i // len(FIRST_NAMES)) % len(LAST_NAMES)]
        customers.append(
            User(
                email=f"{slugify(first)}.{slugify(last)}.{i + 1}@example.com",
                password_hash=password_hash,
                full_name=f"{first} {last}",
                role="customer",
                created_at=founded + timedelta(days=rng.randint(0, 120)),
            )
        )
    session.add(demo)
    session.add_all(customers)
    await session.flush()
    await save_licence(
        session,
        demo.id,
        LicenceIn.model_validate(
            {**SAMPLE_FIELDS.model_dump(by_alias=False), "source": "demo", "confidence": 0.97}
        ),
    )

    # Fleet
    cars: list[Car] = []
    for car_seed in CARS:
        vendor_seed = next(v for v in VENDORS if v.key == car_seed.vendor)
        location = by_code[car_seed.hub or vendor_seed.home]
        car = _car(car_seed, vendors[car_seed.vendor], location, rng)
        car.created_at = founded if car_seed.status == "active" else now - timedelta(days=1)
        cars.append(car)
    session.add_all(cars)
    await session.flush()

    # History
    active = [car for car in cars if car.status == "active"]
    falcon = vendors["falcon"]
    showcase_cars = {
        car.model: car
        for car in active
        if car.vendor_id == falcon.id and car.model in SHOWCASE_MODELS
    }
    world = history.World(
        settings=settings,
        rng=rng,
        now=now,
        locations=locations,
        customers=customers,
        vendor_staff=staff,
        commission_bps={vendor.id: settings.default_commission_bps for vendor in vendors.values()},
        events=MARKET_EVENTS,
        references=set(),
        reserved={
            car.id: (now - SHOWCASE_WINDOW[0], now + SHOWCASE_WINDOW[1])
            for car in showcase_cars.values()
        },
    )
    demo_rentals: list[tuple[datetime, datetime]] = []

    def pick_customer(status: str, pickup_at: datetime, return_at: datetime) -> User:
        if (
            status == "settled"
            and len(demo_rentals) < 7
            and rng.random() < 0.006
            and all(return_at < start or pickup_at > end for start, end in demo_rentals)
        ):
            demo_rentals.append((pickup_at, return_at))
            return demo
        return rng.choice(customers)

    odometer = {car.id: car.odometer_km for car in active}
    rows = history.generate(world, active, odometer, pick_customer)
    for car in active:
        car.odometer_km = odometer[car.id]
    await session.flush()
    await history.write(session, rows)

    # Today's situations, through the real services
    showcase = await Showcase(
        session=session,
        settings=settings,
        now=now,
        cars=showcase_cars,
        locations=locations,
        staff=staff[falcon.id],
        demo=demo,
        others=rng.sample(customers, 3),
    ).run()

    await session.execute(
        text(
            """
            UPDATE cars SET rating_avg = stats.avg_rating, review_count = stats.reviews
            FROM (SELECT car_id, round(avg(rating)::numeric, 1) AS avg_rating,
                         count(*) AS reviews
                  FROM reviews GROUP BY car_id) AS stats
            WHERE cars.id = stats.car_id
            """
        )
    )

    # Dynamic pricing: forecast the next 60 days and accept one suggestion as an example.
    suggestions = await pricing.refresh_suggestions(session, today=dubai_date(now))
    first = await session.scalar(
        select(PricingSuggestion)
        .join(Car, Car.id == PricingSuggestion.car_id)
        .where(Car.vendor_id == falcon.id, PricingSuggestion.status == "pending")
        .order_by(PricingSuggestion.start_date, PricingSuggestion.change_bps.desc())
        .limit(1)
    )
    if first is not None and suggestions > 3:
        await pricing.accept(
            session, first.id, vendor_id=falcon.id, user_id=staff[falcon.id].id, now=now
        )
    await session.flush()

    bookings = await session.scalar(select(func.count()).select_from(Booking)) or 0
    return {
        "cars": len(cars),
        "customers": len(customers) + 1,
        "bookings": bookings,
        "ledger_entries": len(rows.entries),
        "pricing_suggestions": suggestions,
        "showcase": len(showcase),
    }
