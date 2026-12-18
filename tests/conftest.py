"""Test harness.

Integration tests run against a real PostgreSQL, because the guarantees under test (exclusion
constraint, deferred ledger trigger, SKIP LOCKED job queue) live in the database:

- locally: an embedded PostgreSQL in `.pgdata-test` (started on first use, stopped at exit);
- in CI: the server in TEST_DATABASE_URL or DATABASE_URL (a `postgres:16` service).

A fresh `sayyara_test` database is created and migrated once per run. Every integration test
starts from the same small world: tables are truncated and the `world` fixture inserts hubs,
licence rules, a vendor with three cars, a customer and an admin. Pure tests (pricing,
policies, forecasting) use none of this and never start the database.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, TypeVar

import httpx
import pytest
from pydantic import BaseModel
from sqlalchemy import insert, text
from sqlalchemy.ext.asyncio import create_async_engine

from app.ai.client import AIResult, AIUnavailable, Status
from app.core.config import API_ROOT, Settings, normalize_database_url
from app.core.db import Base, Database
from app.core.embedded_pg import ensure_database, start_embedded_postgres
from app.core.migrate import upgrade_to_head
from app.core.security import create_access_token, hash_password
from app.core.timeutil import dubai_date, dubai_midnight
from app.main import create_app
from app.modules.admin.models import PlatformSetting
from app.modules.auth.models import User
from app.modules.catalog.defaults import CATEGORY_DEFAULTS
from app.modules.catalog.models import Car, Location, Vendor
from app.modules.licence.models import DriverLicence, LicenceCountryRule
from app.seed.data import COUNTRY_RULES, LOCATIONS

T = TypeVar("T", bound=BaseModel)
TEST_DB = "sayyara_test"
PASSWORD = "Demo@123"


class FakeVision:
    """Stands in for Claude: returns canned structured output and records each call."""

    def __init__(self) -> None:
        self.state: Status = "ready"
        self.responses: dict[str, BaseModel] = {}
        self.calls: list[dict[str, Any]] = []

    def status(self) -> Status:
        return self.state

    async def extract(
        self,
        *,
        feature: str,
        images: Sequence[bytes],
        prompt: str,
        schema: type[T],
        max_tokens: int = 2048,
    ) -> AIResult[T]:
        if self.state != "ready":  # same contract as ClaudeVision
            raise AIUnavailable("AI reading is not available.", details={"reason": self.state})
        self.calls.append({"feature": feature, "images": len(images), "schema": schema})
        return AIResult(data=schema.model_validate(self.responses[feature]), model="fake-claude")


@dataclass
class World:
    """Ids and ready-made auth headers for the seeded test world."""

    vendor_id: uuid.UUID
    other_vendor_id: uuid.UUID
    customer_id: uuid.UUID
    cars: dict[str, int]
    headers: dict[str, dict[str, str]] = field(default_factory=dict)

    def auth(self, who: str, **extra: str) -> dict[str, str]:
        return {**self.headers[who], **extra}


def _admin_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if url:
        return normalize_database_url(url)
    return normalize_database_url(start_embedded_postgres(API_ROOT / ".pgdata-test"))


@pytest.fixture(scope="session")
def settings() -> Settings:
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        env="test",
        database_url="postgresql://unused",  # the database fixture provides the real URL
        run_migrations=False,
        seed_on_startup=False,
        jobs_enabled=False,
        rate_limit_enabled=False,
        stripe_secret_key=None,
        log_level="WARNING",
        cookie_secure=False,
    )


@pytest.fixture(scope="session")
async def database(settings: Settings) -> AsyncIterator[Database]:
    admin_url = _admin_url()
    engine = create_async_engine(admin_url, isolation_level="AUTOCOMMIT")
    async with engine.connect() as conn:
        await conn.execute(text(f'DROP DATABASE IF EXISTS "{TEST_DB}" WITH (FORCE)'))
    await engine.dispose()
    url = await ensure_database(admin_url, TEST_DB)
    await upgrade_to_head(url)
    db = Database(url, pool_size=10)
    yield db
    await db.dispose()


@pytest.fixture(scope="session")
def password_hash() -> str:
    return hash_password(PASSWORD)


@pytest.fixture(scope="session")
def fake_vision() -> FakeVision:
    return FakeVision()


@pytest.fixture(scope="session")
def app(settings: Settings, database: Database, fake_vision: FakeVision) -> Any:
    application = create_app(settings, use_lifespan=False)
    application.state.db = database
    application.state.vision = fake_vision
    return application


def make_car(
    vendor_id: uuid.UUID, location_id: int, category: str, daily_aed: int, **kw: Any
) -> Car:
    defaults = CATEGORY_DEFAULTS[category]
    daily = daily_aed * 100
    values: dict[str, Any] = {
        "vendor_id": vendor_id,
        "location_id": location_id,
        "make": "Nissan",
        "model": "Sunny",
        "year": 2024,
        "category": category,
        "seats": 5,
        "doors": 4,
        "transmission": "automatic",
        "fuel": "petrol",
        "color": "White",
        "daily_rate_fils": daily,
        "weekly_rate_fils": daily * 6,
        "monthly_rate_fils": daily * 22,
        "price_floor_fils": daily * 8 // 10,
        "price_ceiling_fils": daily * 15 // 10,
        "deposit_fils": defaults.deposit_fils,
        "excess_fils": defaults.excess_fils,
        "full_cdw_daily_fils": defaults.full_cdw_daily_fils,
        "included_km_per_day": 250,
        "extra_km_fee_fils": defaults.extra_km_fee_fils,
        "refuel_fee_per_eighth_fils": defaults.refuel_fee_per_eighth_fils,
        "min_driver_age": defaults.min_driver_age,
        "features": ["Bluetooth"],
        "images": [],
        "status": "active",
        "odometer_km": 10_000,
    }
    values.update(kw)
    return Car(**values)


@pytest.fixture
async def world(
    database: Database, settings: Settings, password_hash: str, fake_vision: FakeVision
) -> World:
    fake_vision.state = "ready"
    fake_vision.responses.clear()
    fake_vision.calls.clear()
    tables = ", ".join(f'"{table.name}"' for table in Base.metadata.sorted_tables)
    async with database.sessionmaker() as session:
        await session.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
        await session.execute(insert(Location), LOCATIONS)
        await session.execute(insert(LicenceCountryRule), COUNTRY_RULES)
        session.add(PlatformSetting(key="commission_bps", value=1200))
        vendor = Vendor(name="Falcon Test Rentals", slug="falcon-test", status="approved")
        other = Vendor(name="Other Rentals", slug="other", status="approved")
        session.add_all([vendor, other])
        await session.flush()
        users = {
            "customer": User(
                email="customer@test.dev",
                password_hash=password_hash,
                full_name="Alex Sample",
                role="customer",
            ),
            "customer2": User(
                email="second@test.dev",
                password_hash=password_hash,
                full_name="Sam Second",
                role="customer",
            ),
            "vendor": User(
                email="vendor@test.dev",
                password_hash=password_hash,
                full_name="Omar Vendor",
                role="vendor",
                vendor_id=vendor.id,
            ),
            "other_vendor": User(
                email="other@test.dev",
                password_hash=password_hash,
                full_name="Olga Other",
                role="vendor",
                vendor_id=other.id,
            ),
            "admin": User(
                email="admin@test.dev",
                password_hash=password_hash,
                full_name="Nadia Admin",
                role="admin",
            ),
        }
        session.add_all(users.values())
        cars = {
            "economy": make_car(vendor.id, 3, "economy", 100),
            "suv": make_car(vendor.id, 3, "suv", 300, make="Nissan", model="Patrol", seats=7),
            "sports": make_car(vendor.id, 4, "sports", 2000, make="Porsche", model="911"),
            "other": make_car(other.id, 2, "compact", 150, make="Toyota", model="Camry"),
        }
        session.add_all(cars.values())
        await session.flush()
        session.add(
            DriverLicence(
                user_id=users["customer"].id,
                full_name="Alex Sample",
                licence_number_masked="•••• •••• 4821",
                licence_last4="4821",
                issuing_country="GB",
                issue_date=datetime(2016, 4, 2, tzinfo=UTC).date(),
                expiry_date=datetime(2031, 4, 1, tzinfo=UTC).date(),
                date_of_birth=datetime(1992, 7, 15, tzinfo=UTC).date(),
                classes=["B"],
                source="manual",
            )
        )
        await session.commit()
        result = World(
            vendor_id=vendor.id,
            other_vendor_id=other.id,
            customer_id=users["customer"].id,
            cars={name: car.id for name, car in cars.items()},
        )
        for name, user in users.items():
            token = create_access_token(
                user_id=user.id,
                role=user.role,
                vendor_id=user.vendor_id,
                secret=settings.jwt_secret,
                ttl=timedelta(minutes=15),
            )
            result.headers[name] = {"Authorization": f"Bearer {token}"}
    return result


@pytest.fixture
async def client(app: Any, world: World) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
        yield http


def dubai_at(days: int, hour: int = 10) -> datetime:
    """`days` from today at `hour`:00 Dubai time."""
    return dubai_midnight(dubai_date(datetime.now(UTC)) + timedelta(days=days)) + timedelta(
        hours=hour
    )


def rental(car_id: int, start: datetime, days: int = 3, **extra: Any) -> dict[str, Any]:
    return {
        "carId": car_id,
        "pickupLocation": "MARINA",
        "pickupAt": start.isoformat(),
        "returnAt": (start + timedelta(days=days)).isoformat(),
        **extra,
    }


def idem() -> dict[str, str]:
    return {"Idempotency-Key": str(uuid.uuid4())}
