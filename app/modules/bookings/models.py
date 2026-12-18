from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    ForeignKey,
    Identity,
    Index,
    Integer,
    SmallInteger,
    String,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, Timestamped, UUIDPk


class BookingStatus(StrEnum):
    PENDING = "pending"  # held for HOLD_MINUTES while the customer pays
    CONFIRMED = "confirmed"
    PICKED_UP = "picked_up"
    RETURNED = "returned"
    SETTLED = "settled"
    CANCELLED = "cancelled"
    EXPIRED = "expired"


OPEN_STATUSES = (BookingStatus.PENDING, BookingStatus.CONFIRMED, BookingStatus.PICKED_UP)


class Booking(UUIDPk, Timestamped, Base):
    __tablename__ = "bookings"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'confirmed', 'picked_up', 'returned', 'settled', "
            "'cancelled', 'expired')",
            name="status",
        ),
        CheckConstraint("return_at > pickup_at", name="period_order"),
        CheckConstraint(
            "subtotal_fils >= 0 AND vat_fils >= 0 AND total_fils = subtotal_fils + vat_fils",
            name="totals",
        ),
        CheckConstraint("insurance_plan IN ('standard', 'full')", name="insurance_plan"),
        Index("ix_bookings_customer_id_created_at", "customer_id", "created_at"),
        Index("ix_bookings_vendor_id_pickup_at", "vendor_id", "pickup_at"),
        Index("ix_bookings_status_hold_expires_at", "status", "hold_expires_at"),
    )

    reference: Mapped[str] = mapped_column(String(12), unique=True)
    customer_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT")
    )
    car_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("cars.id", ondelete="RESTRICT"))
    vendor_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("vendors.id", ondelete="RESTRICT")
    )
    pickup_location_id: Mapped[int] = mapped_column(SmallInteger, ForeignKey("locations.id"))
    return_location_id: Mapped[int] = mapped_column(SmallInteger, ForeignKey("locations.id"))
    pickup_at: Mapped[datetime]
    return_at: Mapped[datetime]
    status: Mapped[str] = mapped_column(String(12), server_default=BookingStatus.PENDING)
    hold_expires_at: Mapped[datetime | None]
    insurance_plan: Mapped[str] = mapped_column(String(10), server_default="standard")
    extras: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    quote: Mapped[dict[str, Any]] = mapped_column(JSONB)
    rental_days: Mapped[int] = mapped_column(SmallInteger)
    subtotal_fils: Mapped[int] = mapped_column(Integer)
    vat_fils: Mapped[int] = mapped_column(Integer)
    total_fils: Mapped[int] = mapped_column(Integer)
    deposit_fils: Mapped[int] = mapped_column(Integer)
    commission_bps: Mapped[int | None] = mapped_column(Integer)
    licence_status: Mapped[str | None] = mapped_column(String(16))
    requires_licence_review: Mapped[bool] = mapped_column(server_default=text("false"))
    confirmed_at: Mapped[datetime | None]
    cancelled_at: Mapped[datetime | None]
    cancelled_by: Mapped[str | None] = mapped_column(String(10))
    cancel_reason: Mapped[str | None] = mapped_column(String(200))
    cancellation_fee_fils: Mapped[int | None] = mapped_column(Integer)
    refund_fils: Mapped[int | None] = mapped_column(Integer)
    picked_up_at: Mapped[datetime | None]
    returned_at: Mapped[datetime | None]
    settled_at: Mapped[datetime | None]
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())


class BookingEvent(Base):
    """Append-only audit trail; powers the booking and deposit timelines."""

    __tablename__ = "booking_events"
    __table_args__ = (Index("ix_booking_events_booking_id_created_at", "booking_id", "created_at"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    booking_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("bookings.id", ondelete="CASCADE")
    )
    type: Mapped[str] = mapped_column(String(40))
    actor_role: Mapped[str | None] = mapped_column(String(10))
    actor_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    data: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
