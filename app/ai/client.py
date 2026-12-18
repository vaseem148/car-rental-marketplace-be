"""Claude vision with structured outputs, used by the licence scan and the damage check.

- The SDK client is created lazily, on first use: the API starts (and every non-AI feature
  works) without credentials. Credentials come from ANTHROPIC_API_KEY or `ant auth login`.
- Responses are parsed straight into Pydantic models (`messages.parse` + `output_format`).
- `effort: low` keeps extraction fast and cheap; server-side refusal fallbacks
  (`fallbacks="default"`) retry on a fallback model instead of failing the request.
- An authentication error opens a circuit breaker so a bad key does not cost a round trip on
  every request; callers fall back to manual entry or clearly labelled demo results.
"""

from __future__ import annotations

import base64
import os
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Protocol, TypeVar

import anthropic
import structlog
from pydantic import BaseModel

from app.core.config import Settings
from app.core.errors import AppError
from app.core.metrics import AI_REQUESTS

if TYPE_CHECKING:
    from anthropic import AsyncAnthropic
    from anthropic.types.beta import BetaContentBlockParam

log = structlog.get_logger(__name__)

T = TypeVar("T", bound=BaseModel)
Status = Literal["ready", "disabled", "no_credentials", "circuit_open"]
FALLBACK_BETA = "server-side-fallback-2026-07-01"


class AIUnavailable(AppError):
    status_code = 503
    code = "AI_UNAVAILABLE"


class AIFailed(AppError):
    status_code = 502
    code = "AI_FAILED"


@dataclass(frozen=True)
class AIResult[ResultT: BaseModel]:
    data: ResultT
    model: str


class VisionModel(Protocol):
    def status(self) -> Status: ...

    async def extract(
        self,
        *,
        feature: str,
        images: Sequence[bytes],
        prompt: str,
        schema: type[T],
        max_tokens: int = 2048,
    ) -> AIResult[T]: ...


def has_credentials() -> bool:
    """True when the SDK would find credentials: an env var or an `ant auth login` profile."""
    if os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"):
        return True
    try:
        from anthropic.lib.credentials import default_credentials

        return default_credentials() is not None
    except Exception:  # an unreadable profile must never take the API down
        return False


class ClaudeVision:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._client: AsyncAnthropic | None = None
        self._credentials: bool | None = None
        self._open_until = 0.0

    def status(self) -> Status:
        if not self.settings.ai_enabled:
            return "disabled"
        if self._credentials is None:
            self._credentials = has_credentials()
        if not self._credentials:
            return "no_credentials"
        if time.monotonic() < self._open_until:
            return "circuit_open"
        return "ready"

    def _client_or_create(self) -> AsyncAnthropic:
        if self._client is None:
            self._client = anthropic.AsyncAnthropic(
                timeout=self.settings.ai_timeout_seconds, max_retries=1
            )
        return self._client

    def _open_circuit(self) -> None:
        self._open_until = time.monotonic() + self.settings.ai_circuit_breaker_seconds

    async def extract(
        self,
        *,
        feature: str,
        images: Sequence[bytes],
        prompt: str,
        schema: type[T],
        max_tokens: int = 2048,
    ) -> AIResult[T]:
        state = self.status()
        if state != "ready":
            AI_REQUESTS.labels(feature, state).inc()
            raise AIUnavailable(
                "AI reading is not available right now. You can enter the details manually.",
                details={"reason": state},
            )

        content: list[BetaContentBlockParam] = [
            {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": "image/jpeg",
                    "data": base64.standard_b64encode(image).decode("ascii"),
                },
            }
            for image in images
        ]
        content.append({"type": "text", "text": prompt})

        try:
            response = await self._client_or_create().beta.messages.parse(
                model=self.settings.anthropic_model,
                max_tokens=max_tokens,
                betas=[FALLBACK_BETA],
                fallbacks="default",
                output_config={"effort": "low"},
                output_format=schema,
                messages=[{"role": "user", "content": content}],
            )
        except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as exc:
            self._open_circuit()
            AI_REQUESTS.labels(feature, "auth_error").inc()
            log.warning("ai_auth_error", feature=feature, status=exc.status_code)
            raise AIUnavailable(
                "AI reading is not configured correctly. You can enter the details manually.",
                details={"reason": "auth_error"},
            ) from exc
        except anthropic.APITimeoutError as exc:
            AI_REQUESTS.labels(feature, "timeout").inc()
            raise AIFailed(
                "The AI took too long to answer. Please try again.", code="AI_TIMEOUT"
            ) from exc
        except anthropic.APIError as exc:
            AI_REQUESTS.labels(feature, "api_error").inc()
            log.warning("ai_api_error", feature=feature, error=type(exc).__name__)
            raise AIFailed("The AI service returned an error. Please try again.") from exc

        if response.stop_reason == "refusal":
            AI_REQUESTS.labels(feature, "refusal").inc()
            raise AIFailed("The AI declined to read this image.", code="AI_REFUSED")
        parsed = response.parsed_output
        if parsed is None:
            AI_REQUESTS.labels(feature, "unparsed").inc()
            raise AIFailed(
                "The AI answer could not be read. Please try again.", code="AI_UNREADABLE"
            )
        AI_REQUESTS.labels(feature, "ok").inc()
        return AIResult(data=parsed, model=response.model)
