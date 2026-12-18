from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, Float, ForeignKey, Integer, String, Text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, Timestamped, UUIDPk


class DamageReport(UUIDPk, Timestamped, Base):
    """Result of one AI pickup-vs-return photo comparison. Photos are referenced, not copied."""

    __tablename__ = "damage_reports"

    booking_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("bookings.id", ondelete="CASCADE"), index=True
    )
    source: Mapped[str] = mapped_column(String(8))  # claude | demo
    angle: Mapped[str] = mapped_column(String(30))
    summary: Mapped[str] = mapped_column(Text)
    model: Mapped[str | None] = mapped_column(String(40))
    pickup_image: Mapped[str | None] = mapped_column(String(300))
    return_image: Mapped[str | None] = mapped_column(String(300))
    created_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))


class DamageFinding(UUIDPk, Timestamped, Base):
    """A suggested damage item. Nothing is charged until a person confirms it."""

    __tablename__ = "damage_findings"
    __table_args__ = (
        CheckConstraint("status IN ('suggested', 'confirmed', 'dismissed')", name="status"),
        CheckConstraint("severity IN ('minor', 'moderate', 'severe')", name="severity"),
        CheckConstraint("estimate_min_fils <= estimate_max_fils", name="estimate_band"),
    )

    report_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("damage_reports.id", ondelete="CASCADE"), index=True
    )
    booking_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("bookings.id", ondelete="CASCADE"), index=True
    )
    location: Mapped[str] = mapped_column(String(80))
    damage_type: Mapped[str] = mapped_column(String(20))
    severity: Mapped[str] = mapped_column(String(10))
    description: Mapped[str] = mapped_column(Text)
    estimate_min_fils: Mapped[int] = mapped_column(Integer)
    estimate_max_fils: Mapped[int] = mapped_column(Integer)
    confidence: Mapped[float] = mapped_column(Float)
    status: Mapped[str] = mapped_column(String(10), server_default="suggested")
    amount_fils: Mapped[int | None] = mapped_column(Integer)
    charge_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    decided_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    decided_at: Mapped[datetime | None]
