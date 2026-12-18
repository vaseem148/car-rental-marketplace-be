from __future__ import annotations

import uuid
from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request, Response, status
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.client import VisionModel
from app.ai.images import sample_licence_png
from app.core.db import SessionDep
from app.core.deps import SettingsDep
from app.core.errors import NotFound, Unprocessable
from app.core.http import IMAGE_BODY, read_image_body
from app.core.schemas import ApiModel
from app.core.timeutil import dubai_date, dubai_today, utcnow
from app.modules.auth.deps import CustomerUser
from app.modules.catalog.service import get_public_car, make_window
from app.modules.licence import service
from app.modules.licence.models import DriverLicence
from app.modules.licence.schemas import (
    CountryRuleOut,
    LicenceCheckIn,
    LicenceCheckOut,
    LicenceIn,
    LicenceSummaryOut,
    ScanOut,
)

router = APIRouter(prefix="/api", tags=["licence"])


def get_vision(request: Request) -> VisionModel:
    vision: VisionModel = request.app.state.vision
    return vision


VisionDep = Annotated[VisionModel, Depends(get_vision)]


class AIStatusOut(ApiModel):
    status: Literal["ready", "disabled", "no_credentials", "circuit_open"]
    model: str
    demo_available: bool = True


@router.get("/ai/status", response_model=AIStatusOut, tags=["ai"])
async def ai_status(vision: VisionDep, settings: SettingsDep) -> AIStatusOut:
    """Whether Claude-powered features are live; without credentials the UI offers manual
    entry and clearly labelled demo results instead."""
    return AIStatusOut(status=vision.status(), model=settings.anthropic_model)


async def _summary(session: AsyncSession, user_id: uuid.UUID) -> LicenceSummaryOut:
    record = await service.get_licence(session, user_id)
    if record is None:
        return LicenceSummaryOut(licence=None, eligibility=None, categories=[])
    today = dubai_today()
    start, end = service.default_rental_dates(today)
    facts = service.facts_from_record(record)
    standard = await service.evaluate_facts(
        session, facts, min_age=21, rental_start=start, rental_end=end, today=today
    )
    return LicenceSummaryOut(
        licence=await service.licence_out(session, record),
        eligibility=service.eligibility_out(standard),
        categories=await service.category_overview(
            session, facts, rental_start=start, rental_end=end, today=today
        ),
    )


@router.get("/licence", response_model=LicenceSummaryOut)
async def get_licence(user: CustomerUser, session: SessionDep) -> LicenceSummaryOut:
    """The confirmed licence (number masked) and which car categories it qualifies for."""
    return await _summary(session, user.id)


@router.put("/licence", response_model=LicenceSummaryOut)
async def save_licence(
    body: LicenceIn, user: CustomerUser, session: SessionDep
) -> LicenceSummaryOut:
    """Stores the details the customer confirmed (after a scan or manual entry)."""
    if body.expiry_date < dubai_today():
        raise Unprocessable("This licence has expired.", code="LICENCE_EXPIRED")
    await service.save_licence(session, user.id, body)
    await session.commit()
    return await _summary(session, user.id)


@router.delete("/licence", status_code=status.HTTP_204_NO_CONTENT)
async def delete_licence(user: CustomerUser, session: SessionDep) -> Response:
    await session.execute(delete(DriverLicence).where(DriverLicence.user_id == user.id))
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/licence/scan", response_model=ScanOut, openapi_extra=IMAGE_BODY)
async def scan_licence(
    request: Request, user: CustomerUser, vision: VisionDep, settings: SettingsDep
) -> ScanOut:
    """Reads a licence photo with Claude vision. The image is processed in memory only and
    is never stored; nothing is saved until the customer confirms the fields.
    503 `AI_UNAVAILABLE` when no credentials are configured: use manual entry or the sample."""
    image = await read_image_body(request, settings.max_upload_mb * 1024 * 1024)
    return await service.scan(vision, image)


@router.post("/licence/scan/sample", response_model=ScanOut)
async def scan_sample() -> ScanOut:
    """Demo: 'scans' the generated sample card and returns fixed fictional fields
    (`source: demo`). Never calls the AI."""
    return service.sample_scan()


@router.get(
    "/licence/sample-image",
    response_class=Response,
    responses={200: {"content": {"image/png": {}}}},
)
async def sample_image() -> Response:
    """A generated, obviously fictional licence (watermarked 'SAMPLE — NOT A REAL DOCUMENT')."""
    return Response(
        sample_licence_png(),
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@router.post("/licence/check", response_model=LicenceCheckOut)
async def check_eligibility(
    body: LicenceCheckIn, user: CustomerUser, session: SessionDep, settings: SettingsDep
) -> LicenceCheckOut:
    """Runs the eligibility rules for the given (or stored) licence against a car and dates,
    or against standard (21+) cars when no car is given. Configurable rules, not legal advice."""
    if body.licence is not None:
        facts = service.facts_from_input(body.licence)
    else:
        record = await service.get_licence(session, user.id)
        if record is None:
            raise NotFound("Add your driving licence first.", code="NO_LICENCE")
        facts = service.facts_from_record(record)

    today = dubai_today()
    start: date
    end: date
    if body.pickup_at and body.return_at:
        window = make_window(
            body.pickup_at, body.return_at, settings, now=utcnow(), enforce_lead_time=False
        )
        start, end = dubai_date(window.pickup_at), dubai_date(window.return_at)
    else:
        start, end = service.default_rental_dates(today)
    min_age = 21
    if body.car_id is not None:
        car, _, _ = await get_public_car(session, body.car_id)
        min_age = car.min_driver_age
    result = await service.evaluate_facts(
        session, facts, min_age=min_age, rental_start=start, rental_end=end, today=today
    )
    base = service.eligibility_out(result)
    return LicenceCheckOut(
        status=base.status,
        checks=base.checks,
        categories=await service.category_overview(
            session, facts, rental_start=start, rental_end=end, today=today
        ),
    )


@router.get("/licence/countries", response_model=list[CountryRuleOut])
async def list_country_rules(session: SessionDep) -> list[CountryRuleOut]:
    """How licences from each country are treated. Countries not listed need an IDP."""
    return await service.country_rules(session)
