from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Any

from sqlalchemy import BigInteger, CheckConstraint, Date, ForeignKey, Index, Integer, String
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, Timestamped, UUIDPk


class MarketEvent(UUIDPk, Timestamped, Base):
    """Configurable UAE demand calendar (approximate dates, editable by admins)."""

    __tablename__ = "market_events"
    __table_args__ = (CheckConstraint("ends_on >= starts_on", name="dates"),)

    name_en: Mapped[str] = mapped_column(String(80))
    name_ar: Mapped[str] = mapped_column(String(80))
    starts_on: Mapped[date] = mapped_column(Date)
    ends_on: Mapped[date] = mapped_column(Date)
    uplift_bps: Mapped[int] = mapped_column(Integer)
    categories: Mapped[list[str] | None] = mapped_column(JSONB)


class PricingSuggestion(UUIDPk, Timestamped, Base):
    __tablename__ = "pricing_suggestions"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'accepted', 'rejected', 'superseded')", name="status"
        ),
        CheckConstraint("end_date >= start_date", name="dates"),
        Index("ix_pricing_suggestions_car_id_status", "car_id", "status"),
    )

    car_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("cars.id", ondelete="CASCADE"))
    start_date: Mapped[date] = mapped_column(Date)
    end_date: Mapped[date] = mapped_column(Date)
    current_rate_fils: Mapped[int] = mapped_column(Integer)
    suggested_rate_fils: Mapped[int] = mapped_column(Integer)
    change_bps: Mapped[int] = mapped_column(Integer)
    forecast_utilisation_bps: Mapped[int] = mapped_column(Integer)
    reasons: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    explanation: Mapped[str] = mapped_column(String(255))
    status: Mapped[str] = mapped_column(String(12), server_default="pending")
    decided_at: Mapped[datetime | None]
    decided_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
