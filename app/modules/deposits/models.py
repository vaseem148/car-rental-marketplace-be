from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, Timestamped, UUIDPk


class Deposit(UUIDPk, Timestamped, Base):
    """Security deposit hold for one booking: authorised at confirmation, then captured in
    part (deductions) and released, at the latest DEPOSIT_RELEASE_DAYS after return."""

    __tablename__ = "deposits"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'authorized', 'released', 'partially_captured', "
            "'captured', 'voided')",
            name="status",
        ),
        CheckConstraint(
            "captured_fils >= 0 AND released_fils >= 0 "
            "AND captured_fils + released_fils <= amount_fils",
            name="amounts",
        ),
    )

    booking_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("bookings.id", ondelete="CASCADE"), unique=True
    )
    amount_fils: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20), server_default="pending")
    captured_fils: Mapped[int] = mapped_column(Integer, server_default="0")
    released_fils: Mapped[int] = mapped_column(Integer, server_default="0")
    outstanding_fils: Mapped[int] = mapped_column(Integer, server_default="0")
    authorization_payment_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    authorized_at: Mapped[datetime | None]
    release_due_at: Mapped[datetime | None]
    settled_at: Mapped[datetime | None]
    settled_by: Mapped[str | None] = mapped_column(String(10))  # vendor | system


class Inspection(UUIDPk, Base):
    __tablename__ = "inspections"
    __table_args__ = (
        UniqueConstraint("booking_id", "kind"),
        CheckConstraint("kind IN ('pickup', 'return')", name="kind"),
        CheckConstraint("fuel_eighths BETWEEN 0 AND 8", name="fuel_eighths"),
        CheckConstraint("odometer_km >= 0", name="odometer"),
    )

    booking_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("bookings.id", ondelete="CASCADE")
    )
    kind: Mapped[str] = mapped_column(String(8))
    odometer_km: Mapped[int] = mapped_column(Integer)
    fuel_eighths: Mapped[int] = mapped_column(SmallInteger)
    photos: Mapped[list[str]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    checklist: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    notes: Mapped[str | None] = mapped_column(Text)
    agreement_accepted: Mapped[bool] = mapped_column(server_default=text("false"))
    agreement_signed_name: Mapped[str | None] = mapped_column(String(120))
    recorded_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    recorded_at: Mapped[datetime] = mapped_column(server_default=func.now())


class BookingCharge(UUIDPk, Timestamped, Base):
    """A deduction from the deposit: computed at return (extra km, fuel, late return) or
    entered by the vendor (Salik tolls, traffic fines, confirmed damage)."""

    __tablename__ = "booking_charges"
    __table_args__ = (
        CheckConstraint(
            "type IN ('extra_km', 'fuel', 'late_return', 'damage', 'salik', 'fine', 'other')",
            name="type",
        ),
        CheckConstraint("status IN ('active', 'void')", name="status"),
        CheckConstraint(
            "amount_fils > 0 AND vat_fils >= 0 AND vat_fils <= amount_fils", name="amount"
        ),
    )

    booking_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("bookings.id", ondelete="CASCADE"), index=True
    )
    type: Mapped[str] = mapped_column(String(12))
    description: Mapped[str] = mapped_column(String(200))
    amount_fils: Mapped[int] = mapped_column(Integer)  # VAT-inclusive
    vat_fils: Mapped[int] = mapped_column(Integer, server_default="0")
    reference: Mapped[str | None] = mapped_column(String(60))
    incurred_at: Mapped[datetime | None]
    source: Mapped[str] = mapped_column(String(8), server_default="vendor")  # auto|vendor|ai
    status: Mapped[str] = mapped_column(String(8), server_default="active")
    damage_finding_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    created_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
