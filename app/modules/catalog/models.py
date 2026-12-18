from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    ForeignKey,
    Identity,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, TSTZRANGE, UUID, Range
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, Timestamped, UUIDPk


class Category(StrEnum):
    ECONOMY = "economy"
    COMPACT = "compact"
    SUV = "suv"
    LUXURY = "luxury"
    SPORTS = "sports"
    VAN = "van"


class CarStatus(StrEnum):
    PENDING = "pending"
    ACTIVE = "active"
    INACTIVE = "inactive"
    REJECTED = "rejected"


class VendorStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    SUSPENDED = "suspended"


class BlockStatus(StrEnum):
    """`hold`, `booked` and `maintenance` occupy the car; `released` frees the range."""

    HOLD = "hold"
    BOOKED = "booked"
    MAINTENANCE = "maintenance"
    RELEASED = "released"


ACTIVE_BLOCK_STATUSES = (BlockStatus.HOLD, BlockStatus.BOOKED, BlockStatus.MAINTENANCE)


class Vendor(UUIDPk, Timestamped, Base):
    __tablename__ = "vendors"
    __table_args__ = (
        CheckConstraint("status IN ('pending', 'approved', 'suspended')", name="status"),
    )

    name: Mapped[str] = mapped_column(String(120))
    slug: Mapped[str] = mapped_column(String(140), unique=True)
    status: Mapped[str] = mapped_column(String(16), server_default=VendorStatus.PENDING)
    tagline: Mapped[str | None] = mapped_column(String(200))
    phone: Mapped[str | None] = mapped_column(String(32))
    email: Mapped[str | None] = mapped_column(String(254))
    brand_color: Mapped[str] = mapped_column(String(9), server_default="#1d4ed8")
    trade_licence_no: Mapped[str | None] = mapped_column(String(40))
    commission_bps: Mapped[int | None] = mapped_column(Integer)
    approved_at: Mapped[datetime | None]


class Location(Base):
    __tablename__ = "locations"

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True)
    code: Mapped[str] = mapped_column(String(20), unique=True)
    name_en: Mapped[str] = mapped_column(String(80))
    name_ar: Mapped[str] = mapped_column(String(80))
    kind: Mapped[str] = mapped_column(String(10))  # airport | city
    emirate: Mapped[str] = mapped_column(String(20))
    lat: Mapped[Decimal] = mapped_column(Numeric(9, 6))
    lng: Mapped[Decimal] = mapped_column(Numeric(9, 6))


class Car(Timestamped, Base):
    """A rentable car. `id` is a BIGINT because the no-overlap exclusion constraint
    uses `int8range(car_id, car_id, '[]')` to compare cars without the btree_gist extension."""

    __tablename__ = "cars"
    __table_args__ = (
        CheckConstraint(
            "category IN ('economy', 'compact', 'suv', 'luxury', 'sports', 'van')",
            name="category",
        ),
        CheckConstraint("status IN ('pending', 'active', 'inactive', 'rejected')", name="status"),
        CheckConstraint(
            "daily_rate_fils > 0 AND weekly_rate_fils > 0 AND monthly_rate_fils > 0",
            name="rates_positive",
        ),
        CheckConstraint(
            "price_floor_fils <= daily_rate_fils AND daily_rate_fils <= price_ceiling_fils",
            name="guardrails",
        ),
        CheckConstraint("deposit_fils >= 0 AND excess_fils >= 0", name="deposit_excess"),
        Index("ix_cars_status_category", "status", "category"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(start=1001), primary_key=True)
    vendor_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("vendors.id", ondelete="CASCADE"), index=True
    )
    location_id: Mapped[int] = mapped_column(SmallInteger, ForeignKey("locations.id"))
    make: Mapped[str] = mapped_column(String(40))
    model: Mapped[str] = mapped_column(String(60))
    year: Mapped[int] = mapped_column(SmallInteger)
    category: Mapped[str] = mapped_column(String(10))
    seats: Mapped[int] = mapped_column(SmallInteger)
    doors: Mapped[int] = mapped_column(SmallInteger, server_default="4")
    transmission: Mapped[str] = mapped_column(String(10))  # automatic | manual
    fuel: Mapped[str] = mapped_column(String(10))  # petrol | diesel | hybrid | electric
    color: Mapped[str | None] = mapped_column(String(30))
    plate_code: Mapped[str | None] = mapped_column(String(20))
    daily_rate_fils: Mapped[int] = mapped_column(Integer)
    weekly_rate_fils: Mapped[int] = mapped_column(Integer)
    monthly_rate_fils: Mapped[int] = mapped_column(Integer)
    price_floor_fils: Mapped[int] = mapped_column(Integer)
    price_ceiling_fils: Mapped[int] = mapped_column(Integer)
    deposit_fils: Mapped[int] = mapped_column(Integer)
    excess_fils: Mapped[int] = mapped_column(Integer)
    full_cdw_daily_fils: Mapped[int] = mapped_column(Integer)
    included_km_per_day: Mapped[int] = mapped_column(Integer, server_default="250")
    extra_km_fee_fils: Mapped[int] = mapped_column(Integer)
    refuel_fee_per_eighth_fils: Mapped[int] = mapped_column(Integer)
    min_driver_age: Mapped[int] = mapped_column(SmallInteger, server_default="21")
    features: Mapped[list[str]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    images: Mapped[list[str]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    photo_is_representative: Mapped[bool] = mapped_column(server_default=text("false"))
    description_en: Mapped[str | None] = mapped_column(Text)
    description_ar: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(10), server_default=CarStatus.PENDING)
    odometer_km: Mapped[int] = mapped_column(Integer, server_default="0")
    rating_avg: Mapped[Decimal | None] = mapped_column(Numeric(2, 1))
    review_count: Mapped[int] = mapped_column(Integer, server_default="0")
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())

    @property
    def title(self) -> str:
        return f"{self.make} {self.model}"


class CarBlock(UUIDPk, Timestamped, Base):
    """Single source of truth for availability. Bookings (holds and confirmed rentals) and
    vendor maintenance windows all live here; the migration adds:

        EXCLUDE USING gist (int8range(car_id, car_id, '[]') WITH &&, period WITH &&)
        WHERE (status IN ('hold', 'booked', 'maintenance'))

    so two active blocks for the same car can never overlap (SQLSTATE 23P01 otherwise).
    Booking periods are half-open [pickup, return + cleaning buffer)."""

    __tablename__ = "car_blocks"
    __table_args__ = (
        CheckConstraint("kind IN ('booking', 'maintenance')", name="kind"),
        CheckConstraint("status IN ('hold', 'booked', 'maintenance', 'released')", name="status"),
        CheckConstraint("NOT isempty(period)", name="period_not_empty"),
        Index("ix_car_blocks_booking_id", "booking_id"),
        Index("ix_car_blocks_car_id_status", "car_id", "status"),
    )

    car_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("cars.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(12))
    booking_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("bookings.id", ondelete="CASCADE")
    )
    period: Mapped[Range[datetime]] = mapped_column(TSTZRANGE)
    status: Mapped[str] = mapped_column(String(12))
    note: Mapped[str | None] = mapped_column(String(200))
    created_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))


class CarRateOverride(Base):
    """A per-day daily rate, written when a vendor accepts a dynamic-pricing suggestion."""

    __tablename__ = "car_rate_overrides"

    car_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("cars.id", ondelete="CASCADE"), primary_key=True
    )
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    daily_rate_fils: Mapped[int] = mapped_column(Integer)
    source: Mapped[str] = mapped_column(String(10), server_default="dynamic")
    suggestion_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
