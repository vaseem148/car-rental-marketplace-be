"""Driver eligibility rules engine (pure). Configurable inputs, not legal advice."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Literal

Status = Literal["eligible", "needs_review", "ineligible"]
Severity = Literal["ok", "review", "block"]
CountryPolicy = Literal["accepted", "home_licence", "idp_required"]

CAR_CLASSES = frozenset({"B", "B1", "BE", "3", "LIGHT", "LIGHT VEHICLE", "LIGHT_VEHICLE"})
MIN_YEARS_HELD = 1


@dataclass(frozen=True)
class LicenceFacts:
    issuing_country: str
    issue_date: date
    expiry_date: date
    date_of_birth: date
    classes: Sequence[str]
    has_international_permit: bool = False


@dataclass(frozen=True)
class Check:
    code: str
    severity: Severity
    message: str
    params: dict[str, Any] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return self.severity == "ok"


@dataclass(frozen=True)
class Eligibility:
    status: Status
    checks: list[Check]


def years_between(start: date, end: date) -> int:
    """Whole years from `start` to `end` (birthdays/anniversaries count on the day)."""
    return end.year - start.year - ((end.month, end.day) < (start.month, start.day))


def evaluate(
    licence: LicenceFacts,
    *,
    min_age: int,
    rental_start: date,
    rental_end: date,
    country_policy: CountryPolicy | None,
    country_name: str | None = None,
    today: date,
    min_years_held: int = MIN_YEARS_HELD,
) -> Eligibility:
    checks: list[Check] = []

    if licence.expiry_date < rental_end:
        checks.append(
            Check(
                "valid_through_rental",
                "block",
                f"The licence expires on {licence.expiry_date.isoformat()}, "
                "before the rental ends.",
                {"expiryDate": licence.expiry_date.isoformat()},
            )
        )
    elif licence.issue_date > today:
        checks.append(Check("valid_through_rental", "block", "The issue date is in the future."))
    else:
        checks.append(
            Check(
                "valid_through_rental",
                "ok",
                "Valid for the whole rental.",
                {"expiryDate": licence.expiry_date.isoformat()},
            )
        )

    age = years_between(licence.date_of_birth, rental_start)
    checks.append(
        Check(
            "minimum_age",
            "ok" if age >= min_age else "block",
            f"Driver is {age}; this car needs {min_age}+.",
            {"age": age, "minAge": min_age},
        )
    )

    held = years_between(licence.issue_date, rental_start)
    checks.append(
        Check(
            "held_long_enough",
            "ok" if held >= min_years_held else "block",
            f"Held for {_years(held)}; at least {_years(min_years_held)} required.",
            {"years": held, "minYears": min_years_held},
        )
    )

    normalized = {re.sub(r"\s+", " ", item.strip().upper()) for item in licence.classes}
    if not normalized:
        checks.append(Check("vehicle_class", "review", "No licence classes were read."))
    elif normalized & CAR_CLASSES:
        checks.append(Check("vehicle_class", "ok", "Licence covers cars."))
    else:
        checks.append(
            Check(
                "vehicle_class",
                "block",
                "The licence does not cover light vehicles (cars).",
                {"classes": sorted(normalized)},
            )
        )

    name = country_name or licence.issuing_country
    params = {"country": licence.issuing_country}
    if country_policy == "accepted":
        checks.append(Check("issuing_country", "ok", f"{name} licence accepted.", params))
    elif country_policy == "home_licence":
        checks.append(
            Check(
                "issuing_country",
                "ok",
                f"Visitors with a {name} licence can drive on it in the UAE.",
                params,
            )
        )
    elif licence.has_international_permit:
        checks.append(
            Check(
                "issuing_country",
                "review",
                "Bring your International Driving Permit; the rental company verifies it "
                "at pickup.",
                params,
            )
        )
    else:
        checks.append(
            Check(
                "issuing_country",
                "review",
                f"A {name} licence needs an International Driving Permit and manual "
                "verification by the rental company.",
                params,
            )
        )

    if any(check.severity == "block" for check in checks):
        status: Status = "ineligible"
    elif any(check.severity == "review" for check in checks):
        status = "needs_review"
    else:
        status = "eligible"
    return Eligibility(status=status, checks=checks)


def mask_licence_number(number: str) -> tuple[str, str]:
    """('••••••4821', '4821'): only the last four characters are ever stored."""
    compact = re.sub(r"[^0-9A-Za-z]", "", number).upper()
    if len(compact) < 4:
        raise ValueError("licence number is too short")
    last4 = compact[-4:]
    return "•" * max(4, len(compact) - 4) + last4, last4


def _years(count: int) -> str:
    return f"{count} year" if count == 1 else f"{count} years"
