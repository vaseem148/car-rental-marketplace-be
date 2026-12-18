"""Payment gateways. Stripe when STRIPE_SECRET_KEY is set, otherwise a mock with the same
states, so every flow (charge, deposit hold, partial capture, release, refund) runs locally.

Deposit holds follow Stripe's manual-capture model: `authorize` creates a PaymentIntent with
`capture_method="manual"`; `capture(amount)` takes part of it and Stripe releases the rest;
`void` cancels the hold entirely.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from typing import Any, Protocol

import stripe

from app.core.config import Settings
from app.core.errors import AppError

DECLINING_TEST_METHODS = {"pm_card_chargeDeclined", "pm_card_visa_chargeDeclined"}
DECLINING_HOLD_METHODS = {"pm_card_chargeDeclinedInsufficientFunds"}


class PaymentError(AppError):
    status_code = 402
    code = "PAYMENT_FAILED"


@dataclass(frozen=True)
class GatewayResult:
    provider: str
    reference: str
    status: str
    amount_fils: int


class PaymentGateway(Protocol):
    name: str

    async def charge(
        self,
        *,
        amount_fils: int,
        description: str,
        payment_method: str,
        idempotency_key: str,
        metadata: dict[str, str],
    ) -> GatewayResult: ...

    async def authorize(
        self,
        *,
        amount_fils: int,
        description: str,
        payment_method: str,
        idempotency_key: str,
        metadata: dict[str, str],
    ) -> GatewayResult: ...

    async def capture(
        self, *, authorization_ref: str, amount_fils: int, idempotency_key: str
    ) -> GatewayResult: ...

    async def void(self, *, authorization_ref: str, idempotency_key: str) -> GatewayResult: ...

    async def refund(
        self, *, charge_ref: str, amount_fils: int, idempotency_key: str
    ) -> GatewayResult: ...


class MockGateway:
    """In-process gateway with Stripe-like references and test payment methods."""

    name = "mock"

    @staticmethod
    def _ref(prefix: str) -> str:
        return f"mock_{prefix}_{uuid.uuid4().hex[:20]}"

    async def charge(
        self,
        *,
        amount_fils: int,
        description: str,
        payment_method: str,
        idempotency_key: str,
        metadata: dict[str, str],
    ) -> GatewayResult:
        if payment_method in DECLINING_TEST_METHODS:
            raise PaymentError("Your card was declined.", code="CARD_DECLINED")
        return GatewayResult(self.name, self._ref("pi"), "succeeded", amount_fils)

    async def authorize(
        self,
        *,
        amount_fils: int,
        description: str,
        payment_method: str,
        idempotency_key: str,
        metadata: dict[str, str],
    ) -> GatewayResult:
        if payment_method in DECLINING_TEST_METHODS | DECLINING_HOLD_METHODS:
            raise PaymentError(
                "The card could not hold the security deposit.", code="DEPOSIT_HOLD_DECLINED"
            )
        return GatewayResult(self.name, self._ref("pi"), "requires_capture", amount_fils)

    async def capture(
        self, *, authorization_ref: str, amount_fils: int, idempotency_key: str
    ) -> GatewayResult:
        return GatewayResult(self.name, authorization_ref, "succeeded", amount_fils)

    async def void(self, *, authorization_ref: str, idempotency_key: str) -> GatewayResult:
        return GatewayResult(self.name, authorization_ref, "canceled", 0)

    async def refund(
        self, *, charge_ref: str, amount_fils: int, idempotency_key: str
    ) -> GatewayResult:
        return GatewayResult(self.name, self._ref("re"), "succeeded", amount_fils)


class StripeGateway:
    """Stripe PaymentIntents (test mode). Calls run in a thread: the sync client is the
    best-supported transport and keeps httpx out of the production dependencies."""

    name = "stripe"

    def __init__(self, secret_key: str, default_payment_method: str) -> None:
        self.client = stripe.StripeClient(secret_key)
        self.default_payment_method = default_payment_method

    async def _call(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            return await asyncio.to_thread(fn, *args, **kwargs)
        except stripe.CardError as exc:
            raise PaymentError(
                exc.user_message or "Your card was declined.", code="CARD_DECLINED"
            ) from exc
        except stripe.StripeError as exc:
            raise PaymentError(
                "The payment provider is unavailable. Please try again.", code="GATEWAY_ERROR"
            ) from exc

    async def _create_intent(
        self,
        *,
        amount_fils: int,
        description: str,
        payment_method: str,
        idempotency_key: str,
        metadata: dict[str, str],
        manual: bool,
    ) -> GatewayResult:
        params: dict[str, Any] = {
            "amount": amount_fils,  # fils are AED's minor unit
            "currency": "aed",
            "payment_method": payment_method or self.default_payment_method,
            "payment_method_types": ["card"],
            "confirm": True,
            "description": description,
            "metadata": metadata,
        }
        if manual:
            params["capture_method"] = "manual"
        intent = await self._call(
            self.client.v1.payment_intents.create,
            params=params,
            options={"idempotency_key": idempotency_key},
        )
        return GatewayResult(self.name, str(intent.id), str(intent.status), amount_fils)

    async def charge(
        self,
        *,
        amount_fils: int,
        description: str,
        payment_method: str,
        idempotency_key: str,
        metadata: dict[str, str],
    ) -> GatewayResult:
        return await self._create_intent(
            amount_fils=amount_fils,
            description=description,
            payment_method=payment_method,
            idempotency_key=idempotency_key,
            metadata=metadata,
            manual=False,
        )

    async def authorize(
        self,
        *,
        amount_fils: int,
        description: str,
        payment_method: str,
        idempotency_key: str,
        metadata: dict[str, str],
    ) -> GatewayResult:
        return await self._create_intent(
            amount_fils=amount_fils,
            description=description,
            payment_method=payment_method,
            idempotency_key=idempotency_key,
            metadata=metadata,
            manual=True,
        )

    async def capture(
        self, *, authorization_ref: str, amount_fils: int, idempotency_key: str
    ) -> GatewayResult:
        intent = await self._call(
            self.client.v1.payment_intents.capture,
            authorization_ref,
            params={"amount_to_capture": amount_fils},
            options={"idempotency_key": idempotency_key},
        )
        return GatewayResult(self.name, str(intent.id), str(intent.status), amount_fils)

    async def void(self, *, authorization_ref: str, idempotency_key: str) -> GatewayResult:
        intent = await self._call(
            self.client.v1.payment_intents.cancel,
            authorization_ref,
            options={"idempotency_key": idempotency_key},
        )
        return GatewayResult(self.name, str(intent.id), str(intent.status), 0)

    async def refund(
        self, *, charge_ref: str, amount_fils: int, idempotency_key: str
    ) -> GatewayResult:
        refund = await self._call(
            self.client.v1.refunds.create,
            params={"payment_intent": charge_ref, "amount": amount_fils},
            options={"idempotency_key": idempotency_key},
        )
        return GatewayResult(self.name, str(refund.id), str(refund.status), amount_fils)


def build_gateway(settings: Settings) -> PaymentGateway:
    if settings.stripe_secret_key:
        return StripeGateway(settings.stripe_secret_key, settings.stripe_test_payment_method)
    return MockGateway()
