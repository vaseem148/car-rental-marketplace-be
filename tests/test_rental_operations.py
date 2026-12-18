"""Pickup, return, deposit deductions, AI damage suggestions and settlement."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import httpx
from sqlalchemy import text

from app.core.config import Settings
from app.core.db import Database
from app.core.jobs import JobContext
from app.core.timeutil import utcnow
from app.modules.deposits.service import release_due_deposits
from tests.conftest import World, idem, rental
from tests.test_bookings import UNBALANCED_SQL, book_and_pay


async def on_the_road(client: httpx.AsyncClient, world: World, car: str = "suv") -> dict[str, Any]:
    """A paid booking starting in two hours, picked up by the vendor."""
    start = utcnow().replace(second=0, microsecond=0) + timedelta(hours=2)
    booking = await book_and_pay(client, world, rental(world.cars[car], start, days=2))
    picked = await client.post(
        f"/api/vendor/bookings/{booking['id']}/pickup",
        json={
            "odometerKm": 10_000,
            "fuelEighths": 8,
            "agreementAccepted": True,
            "signedName": "Alex Sample",
        },
        headers=world.auth("vendor"),
    )
    assert picked.status_code == 200, picked.text
    assert picked.json()["status"] == "picked_up"
    return booking


async def give_back(
    client: httpx.AsyncClient, world: World, booking_id: str, km: int, fuel: int
) -> dict[str, Any]:
    response = await client.post(
        f"/api/vendor/bookings/{booking_id}/return",
        json={"odometerKm": km, "fuelEighths": fuel},
        headers=world.auth("vendor"),
    )
    assert response.status_code == 200, response.text
    return response.json()


async def test_return_computes_charges_and_settlement_captures_them(
    client: httpx.AsyncClient, world: World, database: Database
) -> None:
    booking = await on_the_road(client, world)
    returned = await give_back(client, world, booking["id"], km=10_600, fuel=6)
    assert returned["status"] == "returned"
    auto = {charge["type"]: charge["amountFils"] for charge in returned["charges"]}
    assert auto == {"extra_km": 10_500, "fuel": 14_700}  # 100 km x AED 1, 2/8 x AED 70, + VAT

    salik = await client.post(
        f"/api/vendor/bookings/{booking['id']}/charges",
        json={"type": "salik", "description": "Salik tolls (5 crossings)", "amountFils": 2_000},
        headers=world.auth("vendor"),
    )
    assert salik.status_code in (200, 201), salik.text

    settled = await client.post(
        f"/api/vendor/bookings/{booking['id']}/settle", headers=world.auth("vendor")
    )
    assert settled.status_code == 200, settled.text
    deposit = settled.json()["deposit"]
    assert settled.json()["status"] == "settled"
    assert deposit["status"] == "partially_captured"
    assert deposit["capturedFils"] == 10_500 + 14_700 + 2_000
    assert deposit["capturedFils"] + deposit["releasedFils"] == deposit["amountFils"]
    async with database.sessionmaker() as session:
        assert await session.scalar(UNBALANCED_SQL) == 0


async def test_damage_suggestions_need_a_decision_before_settlement(
    client: httpx.AsyncClient, world: World
) -> None:
    booking = await on_the_road(client, world)
    await give_back(client, world, booking["id"], km=10_200, fuel=8)
    report = await client.post(
        f"/api/vendor/bookings/{booking['id']}/damage-checks",
        json={"demo": True, "angle": "rear-left"},
        headers=world.auth("vendor"),
    )
    assert report.status_code in (200, 201), report.text
    body = report.json()
    assert body["source"] == "demo"
    findings = body["findings"]
    assert len(findings) == 2
    assert all(f["estimateMinFils"] <= f["estimateMaxFils"] for f in findings)

    blocked = await client.post(
        f"/api/vendor/bookings/{booking['id']}/settle", headers=world.auth("vendor")
    )
    assert blocked.status_code == 409
    assert blocked.json()["error"]["code"] == "DAMAGE_REVIEW_PENDING"

    confirm = await client.post(
        f"/api/vendor/damage-findings/{findings[0]['id']}/confirm",
        json={"amountFils": 80_000},
        headers=world.auth("vendor"),
    )
    assert confirm.status_code == 200, confirm.text
    dismiss = await client.post(
        f"/api/vendor/damage-findings/{findings[1]['id']}/dismiss", headers=world.auth("vendor")
    )
    assert dismiss.status_code == 200
    settled = await client.post(
        f"/api/vendor/bookings/{booking['id']}/settle", headers=world.auth("vendor")
    )
    assert settled.json()["deposit"]["capturedFils"] == 80_000


async def test_other_vendors_cannot_operate_the_booking(
    client: httpx.AsyncClient, world: World
) -> None:
    booking = await on_the_road(client, world)
    response = await client.post(
        f"/api/vendor/bookings/{booking['id']}/return",
        json={"odometerKm": 10_100, "fuelEighths": 8},
        headers=world.auth("other_vendor"),
    )
    assert response.status_code == 404


async def test_deposit_is_released_automatically_after_the_release_window(
    client: httpx.AsyncClient, world: World, database: Database, settings: Settings
) -> None:
    booking = await on_the_road(client, world, car="economy")
    await give_back(client, world, booking["id"], km=10_100, fuel=8)

    later = utcnow() + timedelta(days=settings.deposit_release_days, hours=1)
    async with database.sessionmaker() as session:
        await release_due_deposits(JobContext(session, settings, later), {})
        await session.commit()
        status = await session.scalar(
            text("SELECT status FROM deposits WHERE booking_id = :id"), {"id": booking["id"]}
        )
    assert status == "released"
    detail = await client.get(f"/api/bookings/{booking['id']}", headers=world.auth("customer"))
    assert detail.json()["status"] == "settled"
    assert detail.json()["deposit"]["settledBy"] == "system"


async def test_maintenance_uses_the_same_constraint(
    client: httpx.AsyncClient, world: World
) -> None:
    start = utcnow().replace(second=0, microsecond=0) + timedelta(days=3)
    await book_and_pay(client, world, rental(world.cars["economy"], start, days=2))
    clash = await client.post(
        f"/api/vendor/cars/{world.cars['economy']}/maintenance",
        json={
            "start": start.isoformat(),
            "end": (start + timedelta(days=1)).isoformat(),
            "note": "Annual service",
        },
        headers=world.auth("vendor"),
    )
    assert clash.status_code == 409
    assert clash.json()["error"]["code"] == "CAR_UNAVAILABLE"
    later = start + timedelta(days=5)
    ok = await client.post(
        f"/api/vendor/cars/{world.cars['economy']}/maintenance",
        json={
            "start": later.isoformat(),
            "end": (later + timedelta(days=1)).isoformat(),
            "note": "Tyres",
        },
        headers=world.auth("vendor"),
    )
    assert ok.status_code == 201, ok.text
    blocked = await client.post(
        "/api/bookings",
        json=rental(world.cars["economy"], later - timedelta(hours=12), days=1),
        headers=world.auth("customer", **idem()),
    )
    assert blocked.status_code == 409
