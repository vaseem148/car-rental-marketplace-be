from __future__ import annotations

import uuid
from datetime import date, datetime

from sqlalchemy import CheckConstraint, Date, Float, ForeignKey, String, func
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, Timestamped, UUIDPk


class DriverLicence(UUIDPk, Timestamped, Base):
    """The customer's confirmed licence details. The photo is never stored, and the licence
    number is kept masked except for its last four characters."""

    __tablename__ = "driver_licences"
    __table_args__ = (
        CheckConstraint("source IN ('claude', 'demo', 'manual')", name="source"),
        CheckConstraint("expiry_date > issue_date", name="dates"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), unique=True
    )
    full_name: Mapped[str] = mapped_column(String(120))
    licence_number_masked: Mapped[str] = mapped_column(String(40))
    licence_last4: Mapped[str] = mapped_column(String(4))
    issuing_country: Mapped[str] = mapped_column(String(2))
    issue_date: Mapped[date] = mapped_column(Date)
    expiry_date: Mapped[date] = mapped_column(Date)
    date_of_birth: Mapped[date] = mapped_column(Date)
    classes: Mapped[list[str]] = mapped_column(JSONB)
    has_international_permit: Mapped[bool] = mapped_column(server_default="false")
    source: Mapped[str] = mapped_column(String(8))
    confidence: Mapped[float | None] = mapped_column(Float)
    confirmed_at: Mapped[datetime] = mapped_column(server_default=func.now())


class LicenceCountryRule(Base):
    """Configurable eligibility table (not legal advice): how a licence from each issuing
    country is treated. Countries not listed need an International Driving Permit."""

    __tablename__ = "licence_country_rules"
    __table_args__ = (
        CheckConstraint("policy IN ('accepted', 'home_licence', 'idp_required')", name="policy"),
    )

    country_code: Mapped[str] = mapped_column(String(2), primary_key=True)
    name_en: Mapped[str] = mapped_column(String(60))
    name_ar: Mapped[str] = mapped_column(String(60))
    policy: Mapped[str] = mapped_column(String(14))
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())
