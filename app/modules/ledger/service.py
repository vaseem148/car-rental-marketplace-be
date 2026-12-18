"""Double-entry ledger. Every money movement is a transaction whose entries sum to zero
(debits positive, credits negative); the database re-checks this at COMMIT."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.money import allocate, apply_bps
from app.modules.ledger.models import LedgerAccount, LedgerEntry, LedgerTransaction


@dataclass(frozen=True)
class Posting:
    account: str
    amount_fils: int
    vendor_id: uuid.UUID | None = None


class UnbalancedTransaction(ValueError):
    pass


def ensure_balanced(postings: Sequence[Posting]) -> None:
    total = sum(posting.amount_fils for posting in postings)
    if total != 0:
        raise UnbalancedTransaction(f"ledger postings sum to {total}, expected 0")


async def post(
    session: AsyncSession,
    *,
    kind: str,
    memo: str,
    postings: Sequence[Posting],
    at: datetime,
    booking_id: uuid.UUID | None = None,
) -> LedgerTransaction:
    ensure_balanced(postings)
    transaction = LedgerTransaction(
        kind=kind, booking_id=booking_id, memo=memo[:200], created_at=at
    )
    session.add(transaction)
    await session.flush()
    session.add_all(
        LedgerEntry(
            transaction_id=transaction.id,
            account=posting.account,
            vendor_id=posting.vendor_id,
            amount_fils=posting.amount_fils,
            created_at=at,
        )
        for posting in postings
        if posting.amount_fils
    )
    return transaction


@dataclass(frozen=True)
class RentalSplit:
    vendor_net_fils: int
    commission_fils: int
    vat_fils: int


def rental_split(subtotal_fils: int, vat_fils: int, commission_bps: int) -> RentalSplit:
    """The platform keeps its commission on the pre-VAT subtotal; VAT is owed to the FTA."""
    commission = apply_bps(subtotal_fils, commission_bps)
    return RentalSplit(subtotal_fils - commission, commission, vat_fils)


def rental_payment_postings(
    *, total_fils: int, subtotal_fils: int, vat_fils: int, commission_bps: int, vendor_id: uuid.UUID
) -> list[Posting]:
    split = rental_split(subtotal_fils, vat_fils, commission_bps)
    return [
        Posting(LedgerAccount.GATEWAY, total_fils),
        Posting(LedgerAccount.VENDOR_PAYABLE, -split.vendor_net_fils, vendor_id),
        Posting(LedgerAccount.COMMISSION, -split.commission_fils),
        Posting(LedgerAccount.VAT_PAYABLE, -split.vat_fils),
    ]


def refund_postings(
    *,
    refund_fils: int,
    subtotal_fils: int,
    vat_fils: int,
    commission_bps: int,
    vendor_id: uuid.UUID,
) -> list[Posting]:
    """Reverses a rental payment pro rata (largest remainder, so it always balances)."""
    split = rental_split(subtotal_fils, vat_fils, commission_bps)
    vendor_part, commission_part, vat_part = allocate(
        refund_fils, [split.vendor_net_fils, split.commission_fils, split.vat_fils]
    )
    return [
        Posting(LedgerAccount.VENDOR_PAYABLE, vendor_part, vendor_id),
        Posting(LedgerAccount.COMMISSION, commission_part),
        Posting(LedgerAccount.VAT_PAYABLE, vat_part),
        Posting(LedgerAccount.GATEWAY, -refund_fils),
    ]


def deduction_postings(
    *, collected_fils: int, vat_fils: int, vendor_id: uuid.UUID
) -> list[Posting]:
    """Deposit deductions go to the vendor (no commission), VAT on billable items to VAT."""
    return [
        Posting(LedgerAccount.GATEWAY, collected_fils),
        Posting(LedgerAccount.VAT_PAYABLE, -vat_fils),
        Posting(LedgerAccount.VENDOR_PAYABLE, -(collected_fils - vat_fils), vendor_id),
    ]


async def vendor_balance(session: AsyncSession, vendor_id: uuid.UUID) -> int:
    """What the platform owes the vendor (credit balance shown as a positive number)."""
    total = await session.scalar(
        select(func.coalesce(func.sum(LedgerEntry.amount_fils), 0)).where(
            LedgerEntry.account == LedgerAccount.VENDOR_PAYABLE,
            LedgerEntry.vendor_id == vendor_id,
        )
    )
    return -int(total or 0)


async def trial_balance(session: AsyncSession) -> tuple[dict[str, int], int]:
    """Balance per account and the number of unbalanced transactions (always 0)."""
    rows = await session.execute(
        select(LedgerEntry.account, func.sum(LedgerEntry.amount_fils)).group_by(LedgerEntry.account)
    )
    balances = {account: int(total) for account, total in rows}
    unbalanced = await session.scalar(
        select(func.count()).select_from(
            select(LedgerEntry.transaction_id)
            .group_by(LedgerEntry.transaction_id)
            .having(func.sum(LedgerEntry.amount_fils) != 0)
            .subquery()
        )
    )
    return balances, int(unbalanced or 0)
