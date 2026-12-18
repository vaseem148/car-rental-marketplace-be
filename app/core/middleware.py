"""ASGI middleware: request IDs, access logs, Prometheus metrics and rate limiting."""

from __future__ import annotations

import json
import math
import re
import time
import uuid
from collections.abc import Callable

import structlog
from prometheus_client import Counter, Histogram
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.errors import error_body

log = structlog.get_logger("sayyara.http")

HTTP_REQUESTS = Counter("http_requests_total", "HTTP requests", ["method", "route", "status"])
HTTP_LATENCY = Histogram(
    "http_request_duration_seconds",
    "HTTP request latency",
    ["method", "route"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10),
)

_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{8,64}$")


class RequestContextMiddleware:
    """Assigns a request ID (or trusts a well-formed incoming X-Request-ID), binds it to every
    log line, echoes it in the response and records latency per route template."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = dict(scope.get("headers") or [])
        incoming = headers.get(b"x-request-id", b"").decode("latin-1")
        request_id = incoming if _REQUEST_ID.match(incoming) else uuid.uuid4().hex
        scope.setdefault("state", {})["request_id"] = request_id
        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(request_id=request_id)

        status_holder = {"status": 500}
        started = time.perf_counter()

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                status_holder["status"] = message["status"]
                message.setdefault("headers", [])
                message["headers"].append((b"x-request-id", request_id.encode()))
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            elapsed = time.perf_counter() - started
            route = scope.get("route")
            template = getattr(route, "path", None) or "unmatched"
            method = scope.get("method", "GET")
            status = status_holder["status"]
            if template not in {"/metrics", "/api/health"}:
                HTTP_REQUESTS.labels(method, template, str(status)).inc()
                HTTP_LATENCY.labels(method, template).observe(elapsed)
                log.info(
                    "request",
                    method=method,
                    path=scope.get("path"),
                    route=template,
                    status=status,
                    duration_ms=round(elapsed * 1000, 1),
                )


class SlidingWindowLimiter:
    """In-memory sliding-window counter (approximated with two fixed windows).

    Per-process by design: with several API instances you would move the counters to Redis
    or Postgres; for one Render instance this keeps the dependency list short."""

    def __init__(self, limit: int, window_seconds: int = 60) -> None:
        self.limit = limit
        self.window = window_seconds
        self._counts: dict[tuple[str, int], int] = {}
        self._last_prune = 0

    def hit(self, key: str, now: float | None = None) -> float | None:
        """Records a request. Returns None if allowed, else seconds to wait."""
        now = time.time() if now is None else now
        current = int(now // self.window)
        if current != self._last_prune:
            self._counts = {k: v for k, v in self._counts.items() if k[1] >= current - 1}
            self._last_prune = current
        elapsed_fraction = (now % self.window) / self.window
        previous = self._counts.get((key, current - 1), 0)
        count = self._counts.get((key, current), 0)
        estimated = previous * (1 - elapsed_fraction) + count
        if estimated + 1 > self.limit:
            return max(1.0, self.window * (1 - elapsed_fraction))
        self._counts[(key, current)] = count + 1
        return None


AUTH_PATHS = ("/api/auth/login", "/api/auth/register", "/api/auth/refresh")


class RateLimitMiddleware:
    def __init__(
        self,
        app: ASGIApp,
        *,
        enabled: Callable[[], bool],
        per_minute: int,
        auth_per_minute: int,
    ) -> None:
        self.app = app
        self.enabled = enabled
        self.general = SlidingWindowLimiter(per_minute)
        self.auth = SlidingWindowLimiter(auth_per_minute)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not self.enabled():
            await self.app(scope, receive, send)
            return
        path: str = scope.get("path", "")
        client = scope.get("client")
        ip = client[0] if client else "unknown"
        limiter, bucket = (
            (self.auth, "auth") if path.startswith(AUTH_PATHS) else (self.general, "api")
        )
        if path.startswith("/api/") and scope.get("method") != "OPTIONS":
            retry_after = limiter.hit(f"{bucket}:{ip}")
            if retry_after is not None:
                body = json.dumps(
                    error_body("RATE_LIMITED", "Too many requests. Please slow down.")
                ).encode()
                await send(
                    {
                        "type": "http.response.start",
                        "status": 429,
                        "headers": [
                            (b"content-type", b"application/json"),
                            (b"retry-after", str(math.ceil(retry_after)).encode()),
                        ],
                    }
                )
                await send({"type": "http.response.body", "body": body})
                return
        await self.app(scope, receive, send)
