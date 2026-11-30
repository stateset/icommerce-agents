"""Card checkout: start a hosted payment, receive the provider's webhook, and the
operator's queue of payments that could not become orders."""

from __future__ import annotations

import json
import logging
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Request

from engine_backend.cards import (
    CardProviderError,
    CardProviderRefused,
    amount_mismatched,
    public_card_payment,
    retry_allowed,
    verify_stripe_signature,
)
from engine_backend.stablecoins import PaymentConflict, PaymentNotFound
from engine_backend.store_file import brand_name

from ..context import HostContext
from ..schemas import CardCheckoutRequest

logger = logging.getLogger(__name__)

_PAID_EVENTS = ("checkout.session.completed", "checkout.session.async_payment_succeeded")


def build_router(ctx: HostContext) -> APIRouter:
    router = APIRouter()
    store = ctx.store
    storefront = ctx.storefront
    config = ctx.card_config
    payments = ctx.card_payments

    def _require_enabled() -> None:
        if not config.enabled:
            raise HTTPException(status_code=404, detail="card checkout is not configured")

    @router.post("/shopping/checkout/card")
    async def start_card_checkout(
        request: CardCheckoutRequest,
        x_session_id: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Record this session's cart as it stands and return the provider's payment
        page for exactly its total. Nothing is ordered here."""
        _require_enabled()
        session = ctx.bound_shopping_context(x_session_id)
        binding = store.binding(session.session_id)
        cart_id = storefront.session_cart_id(session.session_id)
        if cart_id is None:
            raise HTTPException(status_code=409, detail="no cart to check out")
        snapshot = await ctx.cart_payment_snapshot(session, cart_id)
        if not snapshot["items"] or snapshot["grand_total_exact"] is None:
            raise HTTPException(status_code=409, detail="cart is empty")
        # Nobody is sent to pay for stock the store does not hold. The cart's hold is
        # restarted so it covers the time the shopper is away; if it lapses and the
        # stock goes anyway, the commit behind the webhook parks the payment.
        cart = await store.call(lambda c: c.carts.get(cart_id))
        if cart is None or str(cart.status).lower() == "completed":
            raise HTTPException(status_code=409, detail="this cart was already checked out")
        await ctx.require_sellable(cart_id)
        await ctx.require_stock(cart_id)
        await storefront.refresh_cart_holds(cart_id)
        customer = await store.call(lambda c: c.customers.get(binding.subject_id))
        if customer is None:
            raise HTTPException(status_code=409, detail="customer no longer exists")
        try:
            payment = await payments.start(
                session_id=session.session_id,
                customer_id=binding.subject_id,
                customer_email=customer.email,
                store_id=binding.store_id,
                cart_id=cart_id,
                cart_snapshot=snapshot,
                shipping_address=request.shipping_address.model_dump(mode="json"),
                description=f"Order from {brand_name()}",
            )
        except PaymentConflict as error:
            ctx.metrics.card_payment("start", "conflict")
            raise HTTPException(status_code=409, detail=str(error)) from error
        except ValueError as error:
            ctx.metrics.card_payment("start", "rejected")
            raise HTTPException(status_code=422, detail=str(error)) from error
        except CardProviderError as error:
            ctx.metrics.card_payment("start", "provider_error")
            logger.warning("card provider refused a checkout session: %s", error)
            raise HTTPException(
                status_code=502, detail="the card provider could not start a payment"
            ) from error
        ctx.metrics.card_payment("start", "pending")
        return public_card_payment(payment, shopper=True)

    @router.get("/shopping/checkout/card/{payment_id}")
    async def card_payment_status(
        payment_id: str,
        x_session_id: str | None = Header(default=None),
    ) -> dict[str, Any]:
        session = ctx.bound_shopping_context(x_session_id)
        try:
            payment = await payments.get(payment_id, session.session_id)
        except PaymentNotFound as error:
            raise HTTPException(status_code=404, detail="payment not found") from error
        return public_card_payment(payment, shopper=True)

    @router.post("/webhooks/stripe")
    async def stripe_webhook(
        http_request: Request,
        stripe_signature: str | None = Header(default=None, alias="Stripe-Signature"),
    ) -> dict[str, Any]:
        """The provider's report that a payment page was paid or expired.

        Nothing in the body is believed until the signature over the raw bytes
        verifies. A verified event is acknowledged with 200 whatever came of it --
        including a payment that had to be parked -- because a non-2xx asks the
        provider to send it again. The one exception is a host too busy to commit,
        which answers 503 precisely so that it is sent again.
        """
        _require_enabled()
        body = await http_request.body()
        try:
            verify_stripe_signature(body, stripe_signature, config.webhook_secret)
            event = json.loads(body)
            session = event["data"]["object"] if event.get("type") in _PAID_EVENTS else None
        except (ValueError, KeyError, TypeError) as error:
            ctx.metrics.card_payment("webhook", "rejected")
            raise HTTPException(status_code=400, detail="webhook did not verify") from error
        kind = event.get("type")
        if kind == "checkout.session.expired":
            await payments.record_expired((event.get("data") or {}).get("object") or {})
            ctx.metrics.card_payment("webhook", "expired")
            return {"received": True}
        if session is None or session.get("payment_status") != "paid":
            ctx.metrics.card_payment("webhook", "ignored")
            return {"received": True}
        try:
            payment = await payments.record_paid(session)
        except PaymentConflict:
            # another delivery of the same event recorded it first
            ctx.metrics.card_payment("webhook", "duplicate")
            return {"received": True}
        if payment is None:
            ctx.metrics.card_payment("webhook", "recorded")
            return {"received": True}
        try:
            payment = await ctx.complete_card_payment(
                payment["payment_id"], correlation_id=http_request.state.request_id
            )
        except PaymentConflict:
            # another delivery of the same event is already committing it
            ctx.metrics.card_payment("webhook", "duplicate")
            return {"received": True}
        ctx.metrics.card_payment("webhook", payment["state"])
        return {"received": True}

    @router.get("/merchant/card-payments")
    async def card_payment_queue(
        http_request: Request,
        x_session_id: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Card payments that moved money: completed, parked, or refunded. Looking at
        the queue also settles any payment whose commit the host did not finish."""
        _require_enabled()
        session = ctx.bound_merchant_context(x_session_id)
        await ctx.recover_stranded_card_payments(
            session.merchant_id, correlation_id=http_request.state.request_id
        )
        rows = await payments.list_for_operator(session.merchant_id)
        return {"payments": [public_card_payment(row) for row in rows]}

    @router.post("/merchant/card-payments/{payment_id}/refund")
    async def refund_card_payment(
        payment_id: str,
        http_request: Request,
        x_session_id: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Return a parked payment in full. Only money with no order behind it."""
        _require_enabled()
        session = ctx.bound_merchant_context(x_session_id)
        ctx.require_refund_operator(http_request)
        try:
            payment = await payments.refund(payment_id, session.merchant_id)
        except PaymentNotFound as error:
            raise HTTPException(status_code=404, detail="payment not found") from error
        except PaymentConflict as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except CardProviderRefused as error:
            ctx.metrics.card_payment("refund", "refused")
            raise HTTPException(status_code=502, detail=f"refund not made: {error}") from error
        except CardProviderError as error:
            # No answer, or one that does not say what happened.
            ctx.metrics.card_payment("refund", "provider_error")
            raise HTTPException(
                status_code=502,
                detail=(
                    f"the refund's outcome is unknown and it may have been made: {error}. "
                    "Check the provider, then ask again in two minutes; asking again "
                    "cannot refund twice."
                ),
            ) from error
        ctx.metrics.card_payment("refund", "refunded")
        return public_card_payment(payment)

    @router.post("/merchant/card-payments/{payment_id}/retry")
    async def retry_card_payment(
        payment_id: str,
        http_request: Request,
        x_session_id: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Try again to place the order behind a parked payment, once whatever stopped
        it (usually stock) has been put right. The cart must still be the one paid for."""
        _require_enabled()
        session = ctx.bound_merchant_context(x_session_id)
        ctx.require_payment_reconciler(http_request)
        try:
            payment = await payments.get(payment_id)
            if payment["store_id"] != session.merchant_id:
                raise PaymentNotFound(payment_id)
            if payment["state"] != "paid_unfulfilled":
                raise PaymentConflict(f"card payment is {payment['state']}")
            if not retry_allowed(payment):
                raise PaymentConflict(
                    "the amount paid did not match the order; refund it instead"
                    if amount_mismatched(payment)
                    else "a refund was asked for, so this payment can only be refunded"
                )
            payment = await ctx.complete_card_payment(
                payment_id, correlation_id=http_request.state.request_id
            )
        except PaymentNotFound as error:
            raise HTTPException(status_code=404, detail="payment not found") from error
        except PaymentConflict as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        ctx.metrics.card_payment("retry", payment["state"])
        return public_card_payment(payment)

    return router
