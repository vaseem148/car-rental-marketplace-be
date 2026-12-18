"""Double-booking stress test against a running API.

    uv run python scripts/concurrency.py [--api http://localhost:4004] [--requests 30]

1. 30 customers' requests for the same car and dates arrive at the same moment.
   Expected: exactly one 201 and 29 x 409 CAR_UNAVAILABLE.
2. Back-to-back rentals: the next pickup exactly one cleaning buffer after the previous
   return succeeds; a pickup inside the buffer is rejected.

Every hold this script creates is cancelled at the end, so it can run again and again.
"""

from __future__ import annotations

import argparse
import asyncio
import random
import sys
import time
import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

DUBAI_OFFSET = timedelta(hours=4)
CUSTOMER = {"email": "customer@sayyara.demo", "password": "Demo@123"}


def dubai_day(days_ahead: int, hour: int) -> datetime:
    today = (datetime.now(UTC) + DUBAI_OFFSET).date() + timedelta(days=days_ahead)
    return datetime(today.year, today.month, today.day, hour, tzinfo=UTC) - DUBAI_OFFSET


async def wait_until_ready(http: httpx.AsyncClient, wait_seconds: float = 300) -> dict[str, Any]:
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            response = await http.get("/api/health")
            body: dict[str, Any] = response.json()
            if response.status_code == 200 and not body.get("seeding"):
                return body
        except httpx.HTTPError:
            pass
        if time.monotonic() > deadline:
            raise SystemExit("API not ready (is it running on the given --api URL?)")
        await asyncio.sleep(2)


async def hold(
    http: httpx.AsyncClient, token: str, car_id: int, start: datetime, end: datetime
) -> httpx.Response:
    return await http.post(
        "/api/bookings",
        json={
            "carId": car_id,
            "pickupLocation": "MARINA",
            "pickupAt": start.isoformat(),
            "returnAt": end.isoformat(),
        },
        headers={"Authorization": f"Bearer {token}", "Idempotency-Key": str(uuid.uuid4())},
    )


async def main(api: str, requests: int) -> int:
    limits = httpx.Limits(max_connections=requests + 5)
    async with httpx.AsyncClient(base_url=api, timeout=60, limits=limits) as http:
        health = await wait_until_ready(http)
        print(f"API {api} ready (migration {health.get('migration')})")
        login = await http.post("/api/auth/login", json=CUSTOMER)
        login.raise_for_status()
        token = login.json()["accessToken"]
        auth = {"Authorization": f"Bearer {token}"}
        buffer_minutes = (await http.get("/api/meta")).json()["cleaningBufferMinutes"]

        offset = random.randint(70, 85)
        start, end = dubai_day(offset, 10), dubai_day(offset + 2, 10)
        search = await http.get(
            "/api/cars",
            params={
                "pickupLocation": "MARINA",
                "pickupAt": start.isoformat(),
                "returnAt": dubai_day(offset + 5, 10).isoformat(),
                "category": "economy",
            },
        )
        car = search.json()["items"][0]
        print(f"Car {car['id']} ({car['title']}), {start:%d %b} -> {end:%d %b}\n")

        created: list[str] = []
        t0 = time.perf_counter()
        responses = await asyncio.gather(
            *(hold(http, token, car["id"], start, end) for _ in range(requests))
        )
        elapsed = time.perf_counter() - t0
        outcome: Counter[str] = Counter()
        for response in responses:
            if response.status_code == 201:
                outcome["201 created"] += 1
                created.append(response.json()["id"])
            else:
                error = response.json()["error"]
                guard = (error.get("details") or {}).get("guard", "-")
                outcome[f"{response.status_code} {error['code']} ({guard})"] += 1
        print(f"1) {requests} parallel requests for the same car and dates ({elapsed:.2f} s)")
        for label, count in sorted(outcome.items()):
            print(f"   {count:>3} x {label}")
        parallel_ok = outcome["201 created"] == 1 and sum(outcome.values()) == requests
        parallel_ok = parallel_ok and all(
            label.startswith(("201", "409 CAR_UNAVAILABLE")) for label in outcome
        )

        next_start = end + timedelta(minutes=buffer_minutes)
        back_to_back = await hold(
            http, token, car["id"], next_start, next_start + timedelta(days=1)
        )
        inside = end + timedelta(minutes=buffer_minutes - 30)
        too_early = await hold(http, token, car["id"], inside, inside + timedelta(days=1))
        if back_to_back.status_code == 201:
            created.append(back_to_back.json()["id"])
        print(f"\n2) Back-to-back with a {buffer_minutes}-minute cleaning buffer")
        print(f"   next pickup at return + {buffer_minutes} min -> {back_to_back.status_code}")
        print(f"   next pickup at return + {buffer_minutes - 30} min -> {too_early.status_code}")
        buffer_ok = back_to_back.status_code == 201 and too_early.status_code == 409

        for booking_id in created:
            await http.post(f"/api/bookings/{booking_id}/cancel", json={}, headers=auth)

    passed = parallel_ok and buffer_ok
    print("\nRESULT:", "PASS" if passed else "FAIL", f"({len(created)} test holds cancelled)")
    return 0 if passed else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--api", default="http://localhost:4004")
    parser.add_argument("--requests", type=int, default=30)
    args = parser.parse_args()
    sys.exit(asyncio.run(main(args.api, args.requests)))
