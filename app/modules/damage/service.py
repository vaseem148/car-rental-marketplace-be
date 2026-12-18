"""AI damage check: Claude compares pickup and return photos of the same angle and suggests
new damage. Suggestions are never charged automatically: a person confirms each one (and sets
the amount) or dismisses it. Repair bands come from a deterministic table, not from the model."""

from __future__ import annotations

import asyncio
import math
import uuid
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import undefer

from app.ai.client import VisionModel
from app.ai.images import prepare_for_vision, sample_damage_pair
from app.core.errors import Conflict, NotFound, Unprocessable
from app.modules.auth.models import User
from app.modules.bookings.models import Booking, BookingStatus
from app.modules.bookings.service import add_event, lock_booking
from app.modules.catalog.models import Car
from app.modules.damage.models import DamageFinding, DamageReport
from app.modules.damage.schemas import (
    DamageAssessment,
    DamageCheckIn,
    DamageFindingOut,
    DamageReportOut,
    DetectedDamage,
)
from app.modules.deposits.models import BookingCharge, Inspection
from app.modules.deposits.service import ensure_vendor_booking
from app.modules.uploads.models import Upload

REPAIR_BANDS_AED: dict[str, tuple[int, int]] = {
    "minor": (250, 750),
    "moderate": (750, 2_500),
    "severe": (2_500, 8_000),
}
CATEGORY_FACTOR: dict[str, float] = {
    "economy": 1.0,
    "compact": 1.0,
    "van": 1.2,
    "suv": 1.3,
    "luxury": 2.0,
    "sports": 2.5,
}
SAMPLE_PICKUP_URL = "/api/damage/samples/pickup.jpg"
SAMPLE_RETURN_URL = "/api/damage/samples/return.jpg"

DAMAGE_PROMPT = """You are assisting a UAE car rental company with a return inspection.
The first image was taken at PICKUP and the second at RETURN, from the same angle.
List only damage that is visible in the RETURN photo and not in the PICKUP photo.
Ignore lighting, reflections, dust, water spots, small framing differences and image quality.
If the two photos do not show the same car from roughly the same angle, set
same_vehicle_and_angle to false and return no damage.
Be conservative and specific about location: a person reviews every suggestion before any
charge is made."""

DEMO_ASSESSMENT = DamageAssessment(
    same_vehicle_and_angle=True,
    summary=(
        "Demo analysis of the bundled sample photos: two new items on the rear-left side "
        "that are not visible at pickup."
    ),
    new_damage=[
        DetectedDamage(
            location="Rear bumper, left corner",
            damage_type="scratch",
            severity="minor",
            description="Three parallel scratches about 15 cm long through the clear coat.",
            confidence=0.91,
        ),
        DetectedDamage(
            location="Rear left door, lower half",
            damage_type="dent",
            severity="moderate",
            description="Shallow dent about 8 cm wide; the paint looks intact.",
            confidence=0.84,
        ),
    ],
)


def estimate_band(severity: str, category: str) -> tuple[int, int]:
    """Repair estimate in fils, rounded to AED 50."""
    low, high = REPAIR_BANDS_AED.get(severity, REPAIR_BANDS_AED["moderate"])
    factor = CATEGORY_FACTOR.get(category, 1.0)

    def to_fils(aed: float) -> int:
        return math.floor(aed * factor / 50 + 0.5) * 50 * 100

    return to_fils(low), to_fils(high)


def finding_out(finding: DamageFinding) -> DamageFindingOut:
    return DamageFindingOut(
        id=finding.id,
        location=finding.location,
        damage_type=finding.damage_type,
        severity=finding.severity,
        description=finding.description,
        estimate_min_fils=finding.estimate_min_fils,
        estimate_max_fils=finding.estimate_max_fils,
        confidence=finding.confidence,
        status=finding.status,
        amount_fils=finding.amount_fils,
        decided_at=finding.decided_at,
    )


def report_out(report: DamageReport, findings: list[DamageFinding]) -> DamageReportOut:
    return DamageReportOut(
        id=report.id,
        source=report.source,
        angle=report.angle,
        summary=report.summary,
        model=report.model,
        pickup_image=report.pickup_image,
        return_image=report.return_image,
        created_at=report.created_at,
        findings=[finding_out(finding) for finding in findings],
    )


async def reports_for(session: AsyncSession, booking_id: uuid.UUID) -> list[DamageReportOut]:
    reports = (
        await session.scalars(
            select(DamageReport)
            .where(DamageReport.booking_id == booking_id)
            .order_by(DamageReport.created_at.desc())
        )
    ).all()
    if not reports:
        return []
    findings = (
        await session.scalars(
            select(DamageFinding)
            .where(DamageFinding.booking_id == booking_id)
            .order_by(DamageFinding.created_at)
        )
    ).all()
    by_report: dict[uuid.UUID, list[DamageFinding]] = {}
    for finding in findings:
        by_report.setdefault(finding.report_id, []).append(finding)
    return [report_out(report, by_report.get(report.id, [])) for report in reports]


async def _inspection_photo(
    session: AsyncSession, booking_id: uuid.UUID, kind: str, upload_id: uuid.UUID
) -> bytes:
    url = f"/api/uploads/{upload_id}"
    inspection = await session.scalar(
        select(Inspection).where(Inspection.booking_id == booking_id, Inspection.kind == kind)
    )
    if inspection is None or url not in inspection.photos:
        raise Unprocessable(
            f"Pick a photo from this booking's {kind} inspection.", code="PHOTO_NOT_IN_INSPECTION"
        )
    upload = await session.scalar(
        select(Upload).where(Upload.id == upload_id).options(undefer(Upload.data))
    )
    if upload is None:
        raise NotFound("Photo not found.", code="UPLOAD_NOT_FOUND")
    return upload.data


async def run_check(
    session: AsyncSession,
    vision: VisionModel,
    user: User,
    booking_id: uuid.UUID,
    body: DamageCheckIn,
    *,
    now: datetime,
) -> DamageReportOut:
    booking = await lock_booking(session, booking_id)
    ensure_vendor_booking(user, booking)
    if booking.status not in (BookingStatus.PICKED_UP, BookingStatus.RETURNED):
        raise Conflict("Damage checks run on returned cars.", code="INVALID_STATUS")
    car = await session.get(Car, booking.car_id)
    category = car.category if car else "economy"

    if body.demo:
        assessment, source, model = DEMO_ASSESSMENT, "demo", None
        pickup_url, return_url = SAMPLE_PICKUP_URL, SAMPLE_RETURN_URL
    else:
        if body.pickup_upload_id is None or body.return_upload_id is None:
            raise Unprocessable(
                "Choose one pickup photo and one return photo of the same angle.",
                code="PHOTOS_REQUIRED",
            )
        pickup_bytes = await _inspection_photo(session, booking.id, "pickup", body.pickup_upload_id)
        return_bytes = await _inspection_photo(session, booking.id, "return", body.return_upload_id)
        images = await asyncio.gather(
            asyncio.to_thread(prepare_for_vision, pickup_bytes),
            asyncio.to_thread(prepare_for_vision, return_bytes),
        )
        result = await vision.extract(
            feature="damage_check",
            images=list(images),
            prompt=DAMAGE_PROMPT,
            schema=DamageAssessment,
            max_tokens=4096,
        )
        assessment, source, model = result.data, "claude", result.model
        pickup_url = f"/api/uploads/{body.pickup_upload_id}"
        return_url = f"/api/uploads/{body.return_upload_id}"

    items = assessment.new_damage if assessment.same_vehicle_and_angle else []
    summary = assessment.summary.strip() or "No new damage found."
    if not assessment.same_vehicle_and_angle:
        summary = (
            "The photos do not seem to show the same car from the same angle. "
            "Retake them and run the check again."
        )
    report = DamageReport(
        created_at=now,
        booking_id=booking.id,
        source=source,
        angle=body.angle,
        summary=summary[:2000],
        model=model,
        pickup_image=pickup_url,
        return_image=return_url,
        created_by=user.id,
    )
    session.add(report)
    await session.flush()
    findings = []
    for item in items[:10]:
        low, high = estimate_band(item.severity, category)
        finding = DamageFinding(
            created_at=now,
            report_id=report.id,
            booking_id=booking.id,
            location=item.location.strip()[:80] or "Unspecified",
            damage_type=item.damage_type,
            severity=item.severity,
            description=item.description.strip()[:1000],
            estimate_min_fils=low,
            estimate_max_fils=high,
            confidence=max(0.0, min(1.0, item.confidence)),
            status="suggested",
        )
        session.add(finding)
        findings.append(finding)
    await session.flush()
    add_event(
        session,
        booking.id,
        "damage_check",
        actor=user,
        data={"source": source, "findings": len(findings)},
        at=now,
    )
    return report_out(report, findings)


async def _finding_for_decision(
    session: AsyncSession, user: User, finding_id: uuid.UUID
) -> tuple[DamageFinding, Booking]:
    finding = await session.scalar(
        select(DamageFinding).where(DamageFinding.id == finding_id).with_for_update()
    )
    if finding is None:
        raise NotFound("Damage suggestion not found.", code="FINDING_NOT_FOUND")
    booking = await lock_booking(session, finding.booking_id)
    ensure_vendor_booking(user, booking)
    if finding.status != "suggested":
        raise Conflict("This suggestion was already reviewed.", code="ALREADY_REVIEWED")
    if booking.status not in (BookingStatus.PICKED_UP, BookingStatus.RETURNED):
        raise Conflict("The deposit for this booking is already settled.", code="INVALID_STATUS")
    return finding, booking


async def confirm_finding(
    session: AsyncSession, user: User, finding_id: uuid.UUID, amount_fils: int, *, now: datetime
) -> DamageFindingOut:
    finding, booking = await _finding_for_decision(session, user, finding_id)
    charge = BookingCharge(
        created_at=now,
        booking_id=booking.id,
        type="damage",
        description=f"{finding.location}: {finding.damage_type} ({finding.severity})"[:200],
        amount_fils=amount_fils,
        vat_fils=0,
        source="ai",
        damage_finding_id=finding.id,
        incurred_at=now,
        created_by=user.id,
    )
    session.add(charge)
    await session.flush()
    finding.status = "confirmed"
    finding.amount_fils = amount_fils
    finding.charge_id = charge.id
    finding.decided_by = user.id
    finding.decided_at = now
    add_event(
        session,
        booking.id,
        "damage_confirmed",
        actor=user,
        data={"location": finding.location, "amountFils": amount_fils},
        at=now,
    )
    return finding_out(finding)


async def dismiss_finding(
    session: AsyncSession, user: User, finding_id: uuid.UUID, *, now: datetime
) -> DamageFindingOut:
    finding, booking = await _finding_for_decision(session, user, finding_id)
    finding.status = "dismissed"
    finding.decided_by = user.id
    finding.decided_at = now
    add_event(
        session,
        booking.id,
        "damage_dismissed",
        actor=user,
        data={"location": finding.location},
        at=now,
    )
    return finding_out(finding)


def sample_image(kind: str) -> bytes:
    pickup, returned = sample_damage_pair()
    if kind == "pickup":
        return pickup
    if kind == "return":
        return returned
    raise NotFound("Unknown sample.", code="NOT_FOUND")
