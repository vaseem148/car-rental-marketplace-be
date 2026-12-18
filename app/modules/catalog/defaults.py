"""Category defaults (AED, stored in fils) used when a vendor does not set a value."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class CategoryDefaults:
    deposit_fils: int
    excess_fils: int
    full_cdw_daily_fils: int
    extra_km_fee_fils: int
    refuel_fee_per_eighth_fils: int
    min_driver_age: int


CATEGORY_DEFAULTS: dict[str, CategoryDefaults] = {
    "economy": CategoryDefaults(100_000, 150_000, 2_500, 50, 3_000, 21),
    "compact": CategoryDefaults(150_000, 200_000, 3_500, 75, 4_000, 21),
    "suv": CategoryDefaults(250_000, 300_000, 5_000, 100, 7_000, 21),
    "van": CategoryDefaults(200_000, 250_000, 4_500, 100, 6_000, 21),
    "luxury": CategoryDefaults(500_000, 500_000, 12_000, 500, 9_000, 25),
    "sports": CategoryDefaults(500_000, 750_000, 18_000, 1_000, 9_000, 25),
}

WEEKLY_FACTOR = 6  # a week costs about six days
MONTHLY_FACTOR = 22  # a month costs about 22 days
FLOOR_BPS = 8_000  # dynamic pricing may go down to 80% of the base rate ...
CEILING_BPS = 15_000  # ... and up to 150%, unless the vendor sets other guardrails
