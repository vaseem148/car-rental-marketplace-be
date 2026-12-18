"""Business metrics exposed on /metrics next to the HTTP ones."""

from prometheus_client import Counter

BOOKING_HOLDS = Counter("sayyara_booking_holds_total", "Booking holds created")
BOOKING_CONFLICTS = Counter(
    "sayyara_booking_conflicts_total", "Bookings rejected by the no-overlap constraint"
)
BOOKINGS_CONFIRMED = Counter("sayyara_bookings_confirmed_total", "Bookings paid and confirmed")
JOBS_PROCESSED = Counter("sayyara_jobs_processed_total", "Background jobs", ["kind", "outcome"])
AI_REQUESTS = Counter("sayyara_ai_requests_total", "Claude vision requests", ["feature", "outcome"])
DEPOSIT_SETTLEMENTS = Counter("sayyara_deposit_settlements_total", "Deposit settlements", ["mode"])
