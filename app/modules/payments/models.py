from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import CheckConstraint, ForeignKey, Integer, String, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, Timestamped, UUIDPk


class Payment(UUIDPk, Timestamped, Base):
    """One row per gateway operation. The mock gateway and Stripe produce the same rows:

    - `charge`         rental total, captured immediately
    - `authorization`  security deposit hold (Stripe: PaymentIntent capture_method=manual)
    - `capture`        partial/full capture of an authorization (deductions)
    - `release`        the uncaptured remainder of an authorization returned to the card
    - `refund`         money returned from a charge (cancellations)
    """

    __tablename__ = "payments"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('charge', 'authorization', 'capture', 'release', 'refund')", name="kind"
        ),
        CheckConstraint("amount_fils >= 0", name="amount_non_negative"),
    )

    booking_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("bookings.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[str] = mapped_column(String(16))
    provider: Mapped[str] = mapped_column(String(10))  # mock | stripe
    provider_ref: Mapped[str] = mapped_column(String(120))
    amount_fils: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20))
    parent_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    meta: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
