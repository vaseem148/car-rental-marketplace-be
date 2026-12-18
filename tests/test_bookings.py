"""Booking lifecycle: holds, idempotency, the exclusion constraint, payment, cancellation."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.core.config import Settings
from app.core.db import Database
from app.core.jobs import run_pending_jobs
from app.core.timeutil import utcnow
from tests.conftest import World, dubai_at, idem, rental

UNBALANCED_SQL = text(
    "SELECT count(*) FROM (SELECT transaction_id FROM ledger_entries "
    "GROUP BY transaction_id HAVING sum(amount_fils) <> 0) AS t"
)


async def hold(
    client: httpx.AsyncClient, world: World, body: dict[str, Any], who: str = "customer"
) -> httpx.Response:
    return await client.post("/api/bookings", json=body, headers=world.auth(who, **idem()))


async def book_and_pay(client: httpx.AsyncClient, world: World, body: dict[str, Any]) -> Any:
    created = await hold(client, world, body)
    assert created.status_code == 201, created.text
    paid = await client.post(
        f"/api/bookings/{created.json()['id']}/pay",
        json={"paymentMethod": "pm_card_visa"},
        headers=world.auth("customer", **idem()),
    )
    assert paid.status_code == 200, paid.text
    return paid.json()


async def test_hold_requires_idempotency_key(client: httpx.AsyncClient, world: World) -> None:
    response = await client.post(
        "/api/bookings",
        json=rental(world.cars["economy"], dubai_at(5)),
        headers=world.auth("customer"),
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "IDEMPOTENCY_KEY_REQUIRED"


async def test_hold_then_replay_and_key_reuse(client: httpx.AsyncClient, world: World) -> None:
    body = rental(world.cars["economy"], dubai_at(5), insurancePlan="full")
    headers = world.auth("customer", **idem())
    first = await client.post("/api/bookings", json=body, headers=headers)
    assert first.status_code == 201, first.text
    booking = first.json()
    assert booking["status"] == "pending"
    assert booking["holdExpiresAt"] is not None
    assert booking["totalFils"] == booking["subtotalFils"] + booking["vatFils"]

    replay = await client.post("/api/bookings", json=body, headers=headers)
    assert replay.status_code == 201
    assert replay.headers["Idempotent-Replayed"] == "true"
    assert replay.json()["id"] == booking["id"]

    other_body = rental(world.cars["economy"], dubai_at(20))
    reused = await client.post("/api/bookings", json=other_body, headers=headers)
    assert reused.status_code == 422
    assert reused.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"


async def test_overlap_is_rejected_and_buffer_is_enforced(
    client: httpx.AsyncClient, world: World, settings: Settings
) -> None:
    car = world.cars["economy"]
    start = dubai_at(10)
    assert (await hold(client, world, rental(car, start, days=2))).status_code == 201

    overlapping = await hold(client, world, rental(car, start + timedelta(days=1)), "customer2")
    assert overlapping.status_code == 409
    error = overlapping.json()["error"]
    assert error["code"] == "CAR_UNAVAILABLE"

    end = start + timedelta(days=2)
    too_soon = rental(car, end + timedelta(minutes=settings.cleaning_buffer_minutes - 30), 1)
    assert (await hold(client, world, too_soon, "customer2")).status_code == 409
    after_buffer = rental(car, end + timedelta(minutes=settings.cleaning_buffer_minutes), 1)
    assert (await hold(client, world, after_buffer, "customer2")).status_code == 201


async def test_thirty_parallel_requests_one_winner(client: httpx.AsyncClient, world: World) -> None:
    body = rental(world.cars["suv"], dubai_at(15), days=3)
    responses = await asyncio.gather(*(hold(client, world, body) for _ in range(30)))
    codes = sorted(response.status_code for response in responses)
    assert codes.count(201) == 1
    assert codes.count(409) == 29
    guards = {r.json()["error"]["details"]["guard"] for r in responses if r.status_code == 409}
    assert guards <= {"exclusion_constraint", "availability_check"}


async def test_pay_confirms_and_posts_balanced_ledger(
    client: httpx.AsyncClient, world: World, database: Database
) -> None:
    booking = await book_and_pay(client, world, rental(world.cars["economy"], dubai_at(7)))
    assert booking["status"] == "confirmed"
    assert booking["deposit"]["status"] == "authorized"
    assert booking["deposit"]["amountFils"] == 100_000
    kinds = sorted(payment["kind"] for payment in booking["payments"])
    assert kinds == ["authorization", "charge"]
    async with database.sessionmaker() as session:
        assert await session.scalar(UNBALANCED_SQL) == 0
        commission = await session.scalar(
            text(
                "SELECT -sum(amount_fils) FROM ledger_entries WHERE account = 'platform_commission'"
            )
        )
    assert commission == booking["subtotalFils"] * 12 // 100


async def test_free_and_late_cancellation(client: httpx.AsyncClient, world: World) -> None:
    early = await book_and_pay(client, world, rental(world.cars["economy"], dubai_at(9), 3))
    cancelled = await client.post(
        f"/api/bookings/{early['id']}/cancel",
        json={"reason": "Plans changed"},
        headers=world.auth("customer"),
    )
    assert cancelled.status_code == 200, cancelled.text
    body = cancelled.json()
    assert (body["status"], body["cancellationFeeFils"]) == ("cancelled", 0)
    assert body["refundFils"] == early["totalFils"]
    assert body["deposit"]["status"] == "voided"

    soon = utcnow().replace(second=0, microsecond=0) + timedelta(hours=30)
    late = await book_and_pay(client, world, rental(world.cars["suv"], soon, 3))
    response = await client.post(
        f"/api/bookings/{late['id']}/cancel", json={}, headers=world.auth("customer")
    )
    assert response.json()["cancellationFeeFils"] == round(late["totalFils"] / 3)


async def test_unpaid_hold_expires_through_the_job_queue(
    client: httpx.AsyncClient, world: World, database: Database, settings: Settings
) -> None:
    body = rental(world.cars["economy"], dubai_at(4))
    first = (await hold(client, world, body)).json()
    assert (await hold(client, world, body, "customer2")).status_code == 409

    processed = await run_pending_jobs(database, settings, now=utcnow() + timedelta(minutes=16))
    assert processed >= 1
    expired = await client.get(f"/api/bookings/{first['id']}", headers=world.auth("customer"))
    assert expired.json()["status"] == "expired"
    assert (await hold(client, world, body, "customer2")).status_code == 201


async def test_customers_cannot_see_each_others_bookings(
    client: httpx.AsyncClient, world: World
) -> None:
    booking = (await hold(client, world, rental(world.cars["economy"], dubai_at(6)))).json()
    response = await client.get(f"/api/bookings/{booking['id']}", headers=world.auth("customer2"))
    assert response.status_code == 404


async def test_database_rejects_unbalanced_ledger_transactions(database: Database) -> None:
    async with database.sessionmaker() as session:
        tx = await session.scalar(
            text(
                "INSERT INTO ledger_transactions (id, kind, memo) "
                "VALUES (gen_random_uuid(), 'test', 'unbalanced') RETURNING id"
            )
        )
        await session.execute(
            text(
                "INSERT INTO ledger_entries (transaction_id, account, amount_fils) "
                "VALUES (:tx, 'gateway_clearing', 100), (:tx, 'vat_payable', -99)"
            ),
            {"tx": tx},
        )
        with pytest.raises(DBAPIError, match="unbalanced"):
            await session.commit()
