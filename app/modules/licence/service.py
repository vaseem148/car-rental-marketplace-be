"""Licence scan (Claude vision), confirmation, storage (masked) and eligibility."""

from __future__ import annotations

import asyncio
import uuid
from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.client import VisionModel
from app.ai.images import prepare_for_vision
from app.core.timeutil import dubai_date, utcnow
from app.modules.licence.eligibility import (
    CountryPolicy,
    Eligibility,
    LicenceFacts,
    evaluate,
    mask_licence_number,
)
from app.modules.licence.models import DriverLicence, LicenceCountryRule
from app.modules.licence.schemas import (
    CategoryEligibility,
    CheckOut,
    CountryRuleOut,
    EligibilityOut,
    ExtractedLicence,
    LicenceFields,
    LicenceIn,
    LicenceOut,
    ScanOut,
)

CATEGORY_MIN_AGE = {
    "economy": 21,
    "compact": 21,
    "suv": 21,
    "van": 21,
    "luxury": 25,
    "sports": 25,
}

LICENCE_PROMPT = """You are helping a UAE car rental marketplace read a customer's driving licence.
Read the licence in the image and return its fields exactly as printed.
- Dates must be ISO 8601 (YYYY-MM-DD). Convert day/month order carefully using the
  licence's own format; if a date is unreadable or absent, return null.
- issuing_country is the ISO 3166-1 alpha-2 code of the country that issued the licence.
- classes are the vehicle categories the licence covers (for example "B" or "LIGHT VEHICLE").
- If the image is not a driving licence, set is_driving_licence to false and leave the other
  fields empty.
- confidence is your overall confidence (0 to 1) that every returned field is correct."""

SAMPLE_FIELDS = LicenceFields(
    full_name="Alex Sample",
    licence_number="SMPL 1234 5678 4821",
    issuing_country="GB",
    issue_date=date(2016, 4, 2),
    expiry_date=date(2031, 4, 1),
    date_of_birth=date(1992, 7, 15),
    classes=["B"],
)


def as_policy(value: str | None) -> CountryPolicy | None:
    if value == "accepted":
        return "accepted"
    if value == "home_licence":
        return "home_licence"
    if value == "idp_required":
        return "idp_required"
    return None


def _scan_warnings(data: ExtractedLicence) -> list[str]:
    warnings: list[str] = []
    if not data.is_driving_licence:
        warnings.append("This does not look like a driving licence.")
    if data.confidence < 0.6:
        warnings.append("Some fields were hard to read. Please check them carefully.")
    for label, value in (
        ("issue date", data.issue_date),
        ("expiry date", data.expiry_date),
        ("date of birth", data.date_of_birth),
    ):
        if value is None:
            warnings.append(f"The {label} could not be read.")
    return warnings


async def scan(vision: VisionModel, image: bytes) -> ScanOut:
    """The photo is resized in memory and sent to Claude; it is never stored or logged."""
    prepared = await asyncio.to_thread(prepare_for_vision, image)
    result = await vision.extract(
        feature="licence_scan",
        images=[prepared],
        prompt=LICENCE_PROMPT,
        schema=ExtractedLicence,
        max_tokens=2048,
    )
    data = result.data
    fields = LicenceFields(
        full_name=data.full_name.strip(),
        licence_number=data.licence_number.strip(),
        issuing_country=data.issuing_country.strip().upper()[:2],
        issue_date=data.issue_date,
        expiry_date=data.expiry_date,
        date_of_birth=data.date_of_birth,
        classes=[item.strip().upper() for item in data.classes if item.strip()],
    )
    return ScanOut(
        source="claude",
        fields=fields,
        confidence=max(0.0, min(1.0, data.confidence)),
        warnings=_scan_warnings(data),
        model=result.model,
    )


def sample_scan() -> ScanOut:
    """Fixed fictional fields for the generated sample card (no AI call, `source: demo`)."""
    return ScanOut(source="demo", fields=SAMPLE_FIELDS, confidence=0.97, warnings=[])


def facts_from_record(record: DriverLicence) -> LicenceFacts:
    return LicenceFacts(
        issuing_country=record.issuing_country,
        issue_date=record.issue_date,
        expiry_date=record.expiry_date,
        date_of_birth=record.date_of_birth,
        classes=list(record.classes),
        has_international_permit=record.has_international_permit,
    )


def facts_from_input(data: LicenceIn) -> LicenceFacts:
    return LicenceFacts(
        issuing_country=data.issuing_country,
        issue_date=data.issue_date,
        expiry_date=data.expiry_date,
        date_of_birth=data.date_of_birth,
        classes=data.classes,
        has_international_permit=data.has_international_permit,
    )


async def evaluate_facts(
    session: AsyncSession,
    facts: LicenceFacts,
    *,
    min_age: int,
    rental_start: date,
    rental_end: date,
    today: date,
) -> Eligibility:
    rule = await session.get(LicenceCountryRule, facts.issuing_country)
    return evaluate(
        facts,
        min_age=min_age,
        rental_start=rental_start,
        rental_end=rental_end,
        country_policy=as_policy(rule.policy) if rule else None,
        country_name=rule.name_en if rule else None,
        today=today,
    )


def eligibility_out(result: Eligibility) -> EligibilityOut:
    return EligibilityOut(
        status=result.status,
        checks=[
            CheckOut(
                code=check.code, severity=check.severity, message=check.message, params=check.params
            )
            for check in result.checks
        ],
    )


def default_rental_dates(today: date) -> tuple[date, date]:
    start = today + timedelta(days=1)
    return start, start + timedelta(days=3)


async def category_overview(
    session: AsyncSession, facts: LicenceFacts, *, rental_start: date, rental_end: date, today: date
) -> list[CategoryEligibility]:
    overview = []
    for category, min_age in CATEGORY_MIN_AGE.items():
        result = await evaluate_facts(
            session,
            facts,
            min_age=min_age,
            rental_start=rental_start,
            rental_end=rental_end,
            today=today,
        )
        overview.append(
            CategoryEligibility(category=category, min_age=min_age, status=result.status)
        )
    return overview


async def get_licence(session: AsyncSession, user_id: uuid.UUID) -> DriverLicence | None:
    return await session.scalar(select(DriverLicence).where(DriverLicence.user_id == user_id))


async def save_licence(session: AsyncSession, user_id: uuid.UUID, data: LicenceIn) -> DriverLicence:
    """Upserts the confirmed details. Only the masked number and its last 4 are stored."""
    masked, last4 = mask_licence_number(data.licence_number)
    values = {
        "user_id": user_id,
        "full_name": data.full_name.strip(),
        "licence_number_masked": masked,
        "licence_last4": last4,
        "issuing_country": data.issuing_country,
        "issue_date": data.issue_date,
        "expiry_date": data.expiry_date,
        "date_of_birth": data.date_of_birth,
        "classes": data.classes,
        "has_international_permit": data.has_international_permit,
        "source": data.source,
        "confidence": data.confidence,
        "confirmed_at": utcnow(),
    }
    stmt = insert(DriverLicence).values(**values)
    await session.execute(
        stmt.on_conflict_do_update(
            index_elements=[DriverLicence.user_id],
            set_={key: stmt.excluded[key] for key in values if key != "user_id"},
        )
    )
    record = await get_licence(session, user_id)
    if record is None:  # pragma: no cover - the upsert above guarantees a row
        raise RuntimeError("licence upsert failed")
    await session.refresh(record)
    return record


async def licence_out(session: AsyncSession, record: DriverLicence) -> LicenceOut:
    rule = await session.get(LicenceCountryRule, record.issuing_country)
    return LicenceOut(
        full_name=record.full_name,
        licence_number_masked=record.licence_number_masked,
        issuing_country=record.issuing_country,
        country_name=rule.name_en if rule else None,
        country_policy=rule.policy if rule else "idp_required",
        issue_date=record.issue_date,
        expiry_date=record.expiry_date,
        date_of_birth=record.date_of_birth,
        classes=list(record.classes),
        has_international_permit=record.has_international_permit,
        source=record.source,
        confidence=record.confidence,
        confirmed_at=record.confirmed_at,
    )


async def eligibility_for_rental(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    min_age: int,
    pickup_at: datetime,
    return_at: datetime,
) -> Eligibility | None:
    """None when the customer has not added a licence yet (they can add it before pickup)."""
    record = await get_licence(session, user_id)
    if record is None:
        return None
    return await evaluate_facts(
        session,
        facts_from_record(record),
        min_age=min_age,
        rental_start=dubai_date(pickup_at),
        rental_end=dubai_date(return_at),
        today=dubai_date(utcnow()),
    )


async def country_rules(session: AsyncSession) -> list[CountryRuleOut]:
    rows = (
        await session.scalars(select(LicenceCountryRule).order_by(LicenceCountryRule.name_en))
    ).all()
    return [
        CountryRuleOut(
            country_code=row.country_code,
            name_en=row.name_en,
            name_ar=row.name_ar,
            policy=as_policy(row.policy) or "idp_required",
        )
        for row in rows
    ]
