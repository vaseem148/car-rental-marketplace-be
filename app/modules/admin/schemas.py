from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import Field

from app.core.schemas import ApiModel


class CountStat(ApiModel):
    total: int
    active: int
    pending: int


class AdminStats(ApiModel):
    customers: int
    vendors: CountStat
    cars: CountStat
    bookings_total: int
    bookings_open: int
    bookings_30d: int
    gmv_30d_fils: int
    commission_30d_fils: int
    ledger_balanced: bool
    jobs_queued: int
    jobs_dead: int
    ai_status: str
    payment_provider: str


class AdminVendorOut(ApiModel):
    id: uuid.UUID
    name: str
    slug: str
    status: str
    email: str | None
    phone: str | None
    trade_licence_no: str | None
    commission_bps: int | None
    cars: int
    created_at: datetime
    approved_at: datetime | None


class AdminCarOut(ApiModel):
    id: int
    title: str
    year: int
    category: str
    status: str
    daily_rate_fils: int
    deposit_fils: int
    image: str | None
    vendor_name: str
    location_code: str
    created_at: datetime


class SettingsOut(ApiModel):
    commission_bps: int
    default_commission_bps: int
    hold_minutes: int
    cleaning_buffer_minutes: int
    free_cancellation_hours: int
    deposit_release_days: int


class SettingsIn(ApiModel):
    commission_bps: int = Field(ge=0, le=3000)


class AccountBalance(ApiModel):
    account: str
    balance_fils: int


class TrialBalanceOut(ApiModel):
    balances: list[AccountBalance]
    total_fils: int
    unbalanced_transactions: int
    balanced: bool


class JobOut(ApiModel):
    id: int
    kind: str
    status: str
    attempts: int
    max_attempts: int
    run_at: datetime
    last_error: str | None
    created_at: datetime
    finished_at: datetime | None
