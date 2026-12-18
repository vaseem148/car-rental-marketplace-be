from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import BigInteger, ForeignKey, Identity, Index, String, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, Timestamped, UUIDPk


class LedgerAccount:
    """Chart of accounts (simplified). Debits are positive, credits negative."""

    GATEWAY = "gateway_clearing"  # asset: money held by the payment processor
    VENDOR_PAYABLE = "vendor_payable"  # liability: owed to a vendor (per vendor_id)
    COMMISSION = "platform_commission"  # revenue
    VAT_PAYABLE = "vat_payable"  # liability: VAT to remit


class LedgerTransaction(UUIDPk, Timestamped, Base):
    __tablename__ = "ledger_transactions"

    kind: Mapped[str] = mapped_column(String(40))
    booking_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("bookings.id", ondelete="SET NULL"), index=True
    )
    memo: Mapped[str] = mapped_column(String(200))


class LedgerEntry(Base):
    """A transaction's entries must sum to zero. The migration enforces it with a DEFERRABLE
    constraint trigger, checked at COMMIT, so no code path can post an unbalanced entry."""

    __tablename__ = "ledger_entries"
    __table_args__ = (Index("ix_ledger_entries_account_vendor_id", "account", "vendor_id"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    transaction_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("ledger_transactions.id", ondelete="CASCADE"), index=True
    )
    account: Mapped[str] = mapped_column(String(40))
    vendor_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    amount_fils: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
