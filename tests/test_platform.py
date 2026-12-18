"""Auth, AI licence scan, dynamic pricing, admin and the operational endpoints."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

import httpx
from sqlalchemy import insert, text
from sqlalchemy.dialects.postgresql import Range

from app.ai.images import sample_licence_png
from app.core.db import Database
from app.core.timeutil import dubai_midnight, dubai_today
from app.modules.catalog.models import CarBlock
from app.modules.dynamic_pricing.models import MarketEvent
from app.modules.licence.schemas import ExtractedLicence
from tests.conftest import PASSWORD, FakeVision, World, dubai_at

# --- Auth ------------------------------------------------------------------------------


async def test_register_login_refresh_rotation_and_reuse_detection(
    app: Any, client: httpx.AsyncClient, world: World, database: Database
) -> None:
    registered = await client.post(
        "/api/auth/register",
        json={"email": "new@test.dev", "password": "Secret123", "fullName": "New Person"},
    )
    assert registered.status_code == 201, registered.text
    assert registered.json()["user"]["role"] == "customer"

    wrong = await client.post(
        "/api/auth/login", json={"email": "new@test.dev", "password": "Wrong1234"}
    )
    assert wrong.status_code == 401
    assert wrong.json()["error"]["code"] == "INVALID_CREDENTIALS"

    login = await client.post(
        "/api/auth/login", json={"email": "new@test.dev", "password": "Secret123"}
    )
    token = login.json()["accessToken"]
    me = await client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert me.json()["email"] == "new@test.dev"

    old_cookie = client.cookies.get("sayyara_refresh")
    assert old_cookie
    rotated = await client.post("/api/auth/refresh")
    assert rotated.status_code == 200
    assert client.cookies.get("sayyara_refresh") != old_cookie

    # Replaying the old token after the grace window revokes the whole token family.
    async with database.sessionmaker() as session:
        await session.execute(
            text("UPDATE refresh_tokens SET rotated_at = rotated_at - interval '1 hour'")
        )
        await session.commit()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as thief:
        thief.cookies.set("sayyara_refresh", old_cookie, path="/api/auth")
        reuse = await thief.post("/api/auth/refresh")
    assert reuse.status_code == 401
    assert reuse.json()["error"]["code"] == "REFRESH_TOKEN_REUSED"
    revoked = await client.post("/api/auth/refresh")  # the legitimate session is gone too
    assert revoked.status_code == 401


async def test_demo_password_and_roles(client: httpx.AsyncClient, world: World) -> None:
    login = await client.post(
        "/api/auth/login", json={"email": "vendor@test.dev", "password": PASSWORD}
    )
    assert login.json()["user"]["role"] == "vendor"
    forbidden = await client.get("/api/admin/stats", headers=world.auth("customer"))
    assert forbidden.status_code == 403
    stats = await client.get("/api/admin/stats", headers=world.auth("admin"))
    assert stats.status_code == 200, stats.text


# --- AI licence scan ---------------------------------------------------------------------


async def test_sample_licence_scan_is_marked_demo(client: httpx.AsyncClient, world: World) -> None:
    response = await client.post("/api/licence/scan/sample", headers=world.auth("customer"))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["source"] == "demo"
    assert body["fields"]["fullName"] == "Alex Sample"
    image = await client.get("/api/licence/sample-image")
    assert image.headers["content-type"] == "image/png"


async def test_licence_scan_with_claude_and_masked_storage(
    client: httpx.AsyncClient, world: World, fake_vision: FakeVision, database: Database
) -> None:
    fake_vision.responses["licence_scan"] = ExtractedLicence(
        is_driving_licence=True,
        full_name="Sam Second",
        licence_number="DL 5550 1234 9876",
        issuing_country="DE",
        issue_date=dubai_today() - timedelta(days=3_000),
        expiry_date=dubai_today() + timedelta(days=2_000),
        date_of_birth=dubai_today() - timedelta(days=12_000),
        classes=["B"],
        confidence=0.93,
    )
    scan = await client.post(
        "/api/licence/scan",
        content=sample_licence_png(),
        headers=world.auth("customer2", **{"Content-Type": "image/png"}),
    )
    assert scan.status_code == 200, scan.text
    assert scan.json()["source"] == "claude"
    assert fake_vision.calls[0]["images"] == 1

    fields = scan.json()["fields"]
    saved = await client.put(
        "/api/licence",
        json={**fields, "source": "claude", "confidence": 0.93},
        headers=world.auth("customer2"),
    )
    assert saved.status_code == 200, saved.text
    stored = await client.get("/api/licence", headers=world.auth("customer2"))
    assert "5550" not in str(stored.json())
    async with database.sessionmaker() as session:
        dump = await session.scalar(text("SELECT row_to_json(d)::text FROM driver_licences d"))
    assert dump is not None
    assert "5550 1234" not in dump


async def test_licence_scan_without_credentials_falls_back(
    client: httpx.AsyncClient, world: World, fake_vision: FakeVision
) -> None:
    fake_vision.state = "no_credentials"
    response = await client.post(
        "/api/licence/scan",
        content=sample_licence_png(),
        headers=world.auth("customer", **{"Content-Type": "image/png"}),
    )
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "AI_UNAVAILABLE"
    assert (
        await client.post("/api/licence/scan/sample", headers=world.auth("customer"))
    ).is_success


# --- Dynamic pricing ---------------------------------------------------------------------


async def test_pricing_suggestions_explain_and_apply(
    client: httpx.AsyncClient, world: World, database: Database
) -> None:
    today = dubai_today()
    async with database.sessionmaker() as session:
        session.add(
            MarketEvent(
                name_en="Test Expo",
                name_ar="معرض",
                starts_on=today + timedelta(days=10),
                ends_on=today + timedelta(days=13),
                uplift_bps=3_000,
            )
        )
        # Busy recent history for the economy car: 90% of the last 60 days rented.
        await session.execute(
            insert(CarBlock),
            [
                {
                    "car_id": world.cars["economy"],
                    "kind": "booking",
                    "status": "booked",
                    "period": Range(
                        dubai_midnight(today - timedelta(days=60 - 10 * i)),
                        dubai_midnight(today - timedelta(days=60 - 10 * i - 9)),
                        bounds="[)",
                    ),
                }
                for i in range(6)
            ],
        )
        await session.commit()

    refreshed = await client.post("/api/vendor/pricing/refresh", headers=world.auth("vendor"))
    assert refreshed.status_code == 200, refreshed.text
    listing = await client.get(
        "/api/vendor/pricing/suggestions?status=pending", headers=world.auth("vendor")
    )
    items = [s for s in listing.json() if s["carId"] == world.cars["economy"]]
    expo = next(s for s in items if "Test Expo" in s["explanation"])
    assert expo["changeBps"] > 0
    assert expo["suggestedRateFils"] <= 15_000  # never above the 150% guardrail

    accepted = await client.post(
        f"/api/vendor/pricing/suggestions/{expo['id']}/accept", headers=world.auth("vendor")
    )
    assert accepted.status_code == 200, accepted.text
    start = dubai_at((date.fromisoformat(expo["startDate"]) - today).days, 10)
    quote = await client.post(
        f"/api/cars/{world.cars['economy']}/quote",
        json={
            "pickupLocation": "MARINA",
            "pickupAt": start.isoformat(),
            "returnAt": (start + timedelta(days=1)).isoformat(),
        },
    )
    rates = quote.json()["dayRates"]
    assert rates[0]["dynamic"] is True
    assert rates[0]["rateFils"] == expo["suggestedRateFils"]


# --- Operations --------------------------------------------------------------------------


async def test_health_metrics_and_error_shape(client: httpx.AsyncClient, world: World) -> None:
    health = await client.get("/api/health")
    assert health.status_code == 200
    assert health.json()["database"] == "ok"
    missing = await client.get("/api/cars/999999")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "CAR_NOT_FOUND"
    assert missing.headers["X-Request-ID"]
    metrics = await client.get("/metrics")
    assert "http_requests" in metrics.text


async def test_search_hides_unavailable_cars(client: httpx.AsyncClient, world: World) -> None:
    start = dubai_at(12)
    params = {
        "pickupLocation": "MARINA",
        "pickupAt": start.isoformat(),
        "returnAt": (start + timedelta(days=2)).isoformat(),
    }
    before = await client.get("/api/cars", params=params)
    ids = {item["id"] for item in before.json()["items"]}
    assert world.cars["economy"] in ids
    hold = await client.post(
        "/api/bookings",
        json={"carId": world.cars["economy"], **params},
        headers=world.auth("customer", **{"Idempotency-Key": "search-test-1"}),
    )
    assert hold.status_code == 201, hold.text
    after = await client.get("/api/cars", params=params)
    assert world.cars["economy"] not in {item["id"] for item in after.json()["items"]}
    calendar = await client.get(
        f"/api/cars/{world.cars['economy']}/availability",
        params={
            "start": start.date().isoformat(),
            "end": (start + timedelta(days=5)).date().isoformat(),
        },
    )
    assert calendar.json()["busy"]
