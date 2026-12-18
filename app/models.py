"""Imports every model so `Base.metadata` is complete (Alembic, tests, seeding)."""

from app.core.db import Base
from app.core.idempotency import IdempotencyKey
from app.core.jobs import Job
from app.modules.admin.models import PlatformSetting
from app.modules.auth.models import RefreshToken, User
from app.modules.bookings.models import Booking, BookingEvent
from app.modules.catalog.models import Car, CarBlock, CarRateOverride, Location, Vendor
from app.modules.damage.models import DamageFinding, DamageReport
from app.modules.deposits.models import BookingCharge, Deposit, Inspection
from app.modules.dynamic_pricing.models import MarketEvent, PricingSuggestion
from app.modules.ledger.models import LedgerEntry, LedgerTransaction
from app.modules.licence.models import DriverLicence, LicenceCountryRule
from app.modules.payments.models import Payment
from app.modules.reviews.models import Review
from app.modules.uploads.models import Upload

__all__ = [
    "Base",
    "Booking",
    "BookingCharge",
    "BookingEvent",
    "Car",
    "CarBlock",
    "CarRateOverride",
    "DamageFinding",
    "DamageReport",
    "Deposit",
    "DriverLicence",
    "IdempotencyKey",
    "Inspection",
    "Job",
    "LedgerEntry",
    "LedgerTransaction",
    "LicenceCountryRule",
    "Location",
    "MarketEvent",
    "Payment",
    "PlatformSetting",
    "PricingSuggestion",
    "RefreshToken",
    "Review",
    "Upload",
    "User",
    "Vendor",
]
