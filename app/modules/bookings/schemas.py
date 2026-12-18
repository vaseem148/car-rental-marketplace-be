from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import Field

from app.core.schemas import ApiModel
from app.modules.catalog.schemas import LocationOut, RentalRequest
from app.modules.damage.schemas import DamageReportOut
from app.modules.licence.schemas import EligibilityOut


class BookingCreateIn(RentalRequest):
    car_id: int


class PayIn(ApiModel):
    payment_method: str = Field(
        default="pm_card_visa",
        max_length=60,
        description="Stripe test payment method. `pm_card_chargeDeclined` simulates a decline.",
    )


class CancelIn(ApiModel):
    reason: str | None = Field(default=None, max_length=200)


class CarBrief(ApiModel):
    id: int
    title: str
    year: int
    category: str
    image: str | None
    photo_is_representative: bool
    plate_code: str | None = None


class VendorBrief(ApiModel):
    id: uuid.UUID
    name: str
    slug: str
    phone: str | None


class CustomerBrief(ApiModel):
    id: uuid.UUID
    full_name: str
    email: str
    phone: str | None


class BookingListItem(ApiModel):
    id: uuid.UUID
    reference: str
    status: str
    car: CarBrief
    vendor: VendorBrief
    customer: CustomerBrief | None = None
    pickup_at: datetime
    return_at: datetime
    pickup_location: LocationOut
    return_location: LocationOut
    rental_days: int
    total_fils: int
    deposit_fils: int
    hold_expires_at: datetime | None
    licence_status: str | None
    requires_licence_review: bool
    created_at: datetime


class EventOut(ApiModel):
    id: int
    type: str
    actor_role: str | None
    data: dict[str, Any]
    created_at: datetime


class PaymentOut(ApiModel):
    id: uuid.UUID
    kind: str
    provider: str
    amount_fils: int
    status: str
    created_at: datetime


class DepositOut(ApiModel):
    status: str
    amount_fils: int
    captured_fils: int
    released_fils: int
    outstanding_fils: int
    authorized_at: datetime | None
    release_due_at: datetime | None
    settled_at: datetime | None
    settled_by: str | None


class ChargeOut(ApiModel):
    id: uuid.UUID
    type: str
    description: str
    amount_fils: int
    vat_fils: int
    reference: str | None
    incurred_at: datetime | None
    source: str
    status: str
    created_at: datetime


class InspectionOut(ApiModel):
    kind: str
    odometer_km: int
    fuel_eighths: int
    photos: list[str]
    checklist: dict[str, Any]
    notes: str | None
    agreement_accepted: bool
    agreement_signed_name: str | None
    recorded_at: datetime


class CancellationPreview(ApiModel):
    allowed: bool
    fee_fils: int
    refund_fils: int
    free: bool
    free_until: datetime
    reason: str | None = None


class SettlementPreview(ApiModel):
    authorized_fils: int
    deductions_fils: int
    damage_waived_fils: int
    capture_fils: int
    release_fils: int
    outstanding_fils: int
    release_due_at: datetime | None


class ReviewBrief(ApiModel):
    rating: int
    comment: str | None
    created_at: datetime


class BookingDetail(BookingListItem):
    insurance_plan: str
    extras: list[dict[str, Any]]
    quote: dict[str, Any]
    subtotal_fils: int
    vat_fils: int
    commission_bps: int | None = None
    confirmed_at: datetime | None
    cancelled_at: datetime | None
    cancelled_by: str | None
    cancel_reason: str | None
    cancellation_fee_fils: int | None
    refund_fils: int | None
    picked_up_at: datetime | None
    returned_at: datetime | None
    settled_at: datetime | None
    deposit: DepositOut | None
    charges: list[ChargeOut]
    inspections: list[InspectionOut]
    payments: list[PaymentOut]
    events: list[EventOut]
    cancellation: CancellationPreview | None
    settlement: SettlementPreview | None
    licence_check: EligibilityOut | None
    review: ReviewBrief | None
    can_review: bool
    damage_reports: list[DamageReportOut] = Field(default_factory=list)


class ReviewIn(ApiModel):
    rating: int = Field(ge=1, le=5)
    comment: str | None = Field(default=None, max_length=1000)


class BookingStatusFilter(ApiModel):
    status: (
        Literal["pending", "confirmed", "picked_up", "returned", "settled", "cancelled", "expired"]
        | None
    ) = None
