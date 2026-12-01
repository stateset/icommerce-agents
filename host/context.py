"""Everything the route modules share: one engine store, both backends, the kernel
client, both agents, both session registries, metrics, and the settings. Built once by
``create_app`` and closed over by every ``build_router``.

The helpers here are the ones more than one surface needs -- binding a session header
back to a principal, the operator-authority checks, and the cart payload / commit path
that both the direct and the stablecoin checkout share.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal

from commerce_common.streaming import AgentEvent, to_sse
from fastapi import HTTPException, Request
from fastapi.responses import StreamingResponse
from merchant_agent.types import ChangeStatus, MerchantSessionContext, MerchantSessionState
from merchant_agent_runtime import MerchantAgent
from pydantic import BaseModel
from shopping_agent.types import ShoppingSessionContext, ShoppingSessionState
from shopping_agent_runtime import ShoppingAgent
from stateset_embedded import CartAddress

from engine_backend.cards import (
    COMMIT_STALE_SECONDS,
    PAID_STALE_SECONDS,
    CardConfig,
    CardPayments,
)
from engine_backend.kernel import KernelClient
from engine_backend.merchant import EngineMerchant
from engine_backend.stablecoins import (
    PaymentConflict,
    StablecoinConfig,
    StablecoinPayments,
    digest,
)
from engine_backend.staging import load_evidence
from engine_backend.store import EngineStore
from engine_backend.storefront import EngineStorefront, InventoryCommitBusy

from .auth import Authenticator, Identity
from .autopilot import Autopilot
from .metrics import HostMetrics
from .response_policy import TurnResponsePolicy, replace_latest_assistant_text
from .sessions import ChatTurnBusy, ClaimedChat, SessionRegistry
from .settings import HostSettings

logger = logging.getLogger(__name__)

_ROWAN_EMAIL = "rowan@example.invalid"
_OPERATOR_ID = "user:acme-operator"


@dataclass
class HostContext:
    settings: HostSettings
    store: EngineStore
    storefront: EngineStorefront
    kernel: KernelClient
    merchant: EngineMerchant
    authenticator: Authenticator
    stablecoin_config: StablecoinConfig
    stablecoin_payments: StablecoinPayments
    card_config: CardConfig
    card_payments: CardPayments
    anthropic_client: Any
    shopping_agent: ShoppingAgent
    merchant_agent: MerchantAgent
    shopping_sessions: SessionRegistry[ShoppingSessionState]
    merchant_sessions: SessionRegistry[MerchantSessionState]
    metrics: HostMetrics
    autopilot: Autopilot
    # The schedule's task while the host is up; ``None`` when runs are on demand only.
    autopilot_task: asyncio.Task[None] | None = None

    # -- Bindings -----------------------------------------------------------------

    def bound_shopping_context(self, x_session_id: str | None) -> ShoppingSessionContext:
        session_id = _session_id(x_session_id)
        try:
            binding = self.store.binding(session_id)
        except KeyError as error:
            raise HTTPException(status_code=401, detail="unknown session") from error
        if binding.kind != "customer":
            raise HTTPException(status_code=401, detail="not a shopping session")
        return ShoppingSessionContext(session_id=session_id, user_id=binding.subject_id)

    def bound_merchant_context(self, x_session_id: str | None) -> MerchantSessionContext:
        session_id = _session_id(x_session_id)
        try:
            binding = self.store.binding(session_id)
        except KeyError as error:
            raise HTTPException(status_code=401, detail="unknown session") from error
        if binding.kind != "operator":
            raise HTTPException(status_code=401, detail="not a merchant session")
        return MerchantSessionContext(
            session_id=session_id, merchant_id=self.store.store_id, operator=binding.subject_id
        )

    def require_payment_reconciler(self, request: Request) -> None:
        if self.authenticator.config.mode == "demo":
            return
        identity: Identity | None = request.state.identity
        if identity is None or not identity.permits(
            role="merchant_admin", scope="payments:reconcile"
        ):
            raise HTTPException(status_code=403, detail="payment reconciliation access required")

    def require_autopilot_operator(self, request: Request) -> None:
        if self.authenticator.config.mode == "demo":
            return
        identity: Identity | None = request.state.identity
        if identity is None or not identity.permits(
            role="merchant_admin", scope="autopilot:manage"
        ):
            raise HTTPException(status_code=403, detail="autopilot management access required")

    def require_refund_operator(self, request: Request) -> None:
        if self.authenticator.config.mode == "demo":
            return
        identity: Identity | None = request.state.identity
        if identity is None or not identity.permits(role="merchant_admin", scope="payments:refund"):
            raise HTTPException(status_code=403, detail="payment refund access required")

    # -- Cart payloads and the governed commit ------------------------------------

    async def cart_payload(self, session: ShoppingSessionContext, cart: Any) -> dict[str, Any]:
        payload = cart.model_dump(mode="json")
        # The engine's own exact decimal totals, not a figure recomputed from the
        # ``float`` prices above: the browser displays these as given, never multiplies.
        exact = await self.storefront.cart_exact_totals(session)
        for item in payload["items"]:
            item["total_exact"] = exact["line_totals_exact"].get(item["product_id"])
        payload["subtotal_exact"] = exact["subtotal_exact"]
        payload["grand_total_exact"] = exact["grand_total_exact"]
        return payload

    async def cart_payment_snapshot(
        self, session: ShoppingSessionContext, cart_id: str
    ) -> dict[str, Any]:
        cart = await self.storefront.get_cart(session)
        payload = await self.cart_payload(session, cart)
        return {
            "cart_id": cart_id,
            "currency": payload["currency"],
            "grand_total_exact": payload["grand_total_exact"],
            "items": [
                {
                    "product_id": item["product_id"],
                    "quantity": item["quantity"],
                    "total_exact": item["total_exact"],
                }
                for item in payload["items"]
            ],
        }

    async def commit_cart(
        self,
        *,
        session_id: str,
        cart_id: str,
        address: CartAddress,
        correlation_id: str,
        paid_cart_digest: str | None = None,
        card_payment_id: str | None = None,
        stablecoin_payment_id: str | None = None,
    ) -> dict[str, Any]:
        """The one path that completes an order: ``checkout.commit`` in the kernel.

        ``stablecoin_payment_id`` names the stablecoin payment this commit is for; as
        with a card payment, a cart a settled transfer stands against can only be
        committed for that payment.

        ``paid_cart_digest`` is the cart digest a settled payment was quoted against;
        when given, the cart must still be that cart at the moment it is committed.
        ``card_payment_id`` names the card payment this commit is for. A cart the card
        rail has taken money against can only be committed for that payment: checked
        out any other way, the shopper would pay twice, and the card payment would
        later be credited with an order it did not pay for.
        """

        def set_address(c: Any) -> None:
            c.carts.set_shipping_address(cart_id, address)

        # `checkout.commit` allocates stock without checking it, and the engine's cart
        # reservation call does not touch the ledger, so the check is the host's. It
        # runs with the commit as one step: the commit is what takes the stock, and two
        # carts checking before either commits would both pass. The cart is held still
        # for the same reason -- an edit between the check and the commit would be
        # committed unchecked, and for a paid cart would be an order nobody paid for.
        try:
            async with self.storefront.cart_guard(cart_id), self.storefront.inventory_commit():
                # The commit allocates the order's units itself, so the cart's own hold
                # on them comes off first -- and goes back on if no order results.
                await self.storefront.release_cart_holds(cart_id)
                committed = False
                try:
                    # Inside the guard: a card payment that becomes `paid` while this
                    # waits for the cart is seen.
                    await self.require_no_card_payment(cart_id, card_payment_id=card_payment_id)
                    await self.require_no_stablecoin_payment(
                        cart_id, stablecoin_payment_id=stablecoin_payment_id
                    )
                    if paid_cart_digest is not None:
                        await self.require_paid_cart(session_id, cart_id, paid_cart_digest)
                    await self.store.write(session_id, set_address)
                    await self.require_sellable(cart_id)
                    await self.require_stock(cart_id)
                    receipt = await self.kernel.execute(
                        "checkout.commit",
                        {"cart_id": cart_id},
                        idempotency_key=f"checkout-{cart_id}",
                        correlation_id=correlation_id,
                    )
                    committed = receipt.ok
                finally:
                    if not committed:
                        await self.storefront.restore_cart_holds(cart_id)
        except InventoryCommitBusy as error:
            raise HTTPException(status_code=503, detail=str(error)) from error
        self.metrics.kernel_command("checkout.commit", receipt.status or "unknown")
        if not receipt.ok:
            raise HTTPException(
                status_code=422,
                detail={"error_code": receipt.error_code, "error_message": receipt.error_message},
            )
        result = receipt.result or {}
        return {
            "order_number": result.get("order_number"),
            "receipt": receipt.model_dump(mode="json"),
        }

    async def require_no_card_payment(
        self, cart_id: str, *, card_payment_id: str | None = None
    ) -> None:
        """409 ``cart.payment_in_progress`` when the card rail has taken money against
        ``cart_id`` that has not yet ended in an order or a refund, unless the caller
        is acting for one of those payments. Other rails call this before they take
        money, and ``commit_cart`` calls it again as it commits."""
        in_flight = await self.card_payments.in_flight_for_cart(cart_id)
        if in_flight and card_payment_id not in in_flight:
            raise HTTPException(
                status_code=409,
                detail={
                    "error_code": "cart.payment_in_progress",
                    "error_message": "a card payment for this cart is still being settled",
                },
            )

    async def require_no_stablecoin_payment(
        self, cart_id: str, *, stablecoin_payment_id: str | None = None
    ) -> None:
        """409 ``cart.payment_in_progress`` when a stablecoin transfer has, or may have,
        moved against ``cart_id`` and has not ended in an order, unless the caller is
        acting for that payment."""
        holding = await self.stablecoin_payments.holding_for_cart(cart_id)
        if holding and stablecoin_payment_id not in holding:
            raise HTTPException(
                status_code=409,
                detail={
                    "error_code": "cart.payment_in_progress",
                    "error_message": "a stablecoin payment for this cart is still being settled",
                },
            )

    async def require_paid_cart(self, session_id: str, cart_id: str, paid_digest: str) -> None:
        """Refuse to commit a cart that is no longer the one a payment was quoted for.

        Settlement compares these before money moves, but a payment that is parked
        after settlement leaves a live cart behind, and a retry must not commit
        whatever that cart has since become.
        """
        try:
            binding = self.store.binding(session_id)
        except KeyError as error:
            raise PaymentConflict(
                "the shopping session no longer exists, so its cart cannot be ordered; "
                "close the payment as unfulfilled and refund it"
            ) from error
        session = ShoppingSessionContext(session_id=session_id, user_id=binding.subject_id)
        if self.storefront.session_cart_id(session_id) != cart_id:
            raise PaymentConflict("paid cart is no longer attached to its session")
        if digest(await self.cart_payment_snapshot(session, cart_id)) != paid_digest:
            raise PaymentConflict("cart changed after it was paid for")

    async def require_sellable(self, cart_id: str) -> None:
        """409 ``cart.unavailable_product`` when a cart holds a product that was paused
        after it was added. A pause takes effect on bags that already hold the product,
        not only on new ones."""
        off = await self.storefront.lines_off_sale(cart_id)
        if off:
            raise HTTPException(
                status_code=409,
                detail={
                    "error_code": "cart.unavailable_product",
                    "error_message": "no longer for sale: " + ", ".join(off),
                },
            )

    async def require_stock(self, cart_id: str) -> None:
        """409 ``cart.insufficient_stock`` when a cart line exceeds tracked stock."""
        short = await self.storefront.stock_shortfalls(cart_id)
        if short:
            raise HTTPException(
                status_code=409,
                detail={
                    "error_code": "cart.insufficient_stock",
                    "error_message": "; ".join(
                        f"{sku}: {wanted} in the cart, {available} available"
                        for sku, wanted, available in short
                    ),
                },
            )

    async def complete_settled_payment(
        self,
        payment_id: str,
        payment: dict[str, Any],
        *,
        resume: bool,
        correlation_id: str,
        failure: str,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Commit the cart behind a settled stablecoin payment and mark it completed.

        Both the shopper's settle route and the operator's reconciliation route end
        here. The payment moves ``settled`` -> ``checkout_committing`` -> ``completed``;
        any failure in between parks it in ``reconciliation_required`` with ``failure``
        as its error and re-raises, so a settled transfer can never be charged twice and
        never silently stays in ``checkout_committing``. ``resume`` lets the shopper
        route re-enter a commit an earlier request started.
        """
        session_id = payment["session_id"]
        from_states = {"settled", "checkout_committing"} if resume else {"settled"}
        payment = await self.stablecoin_payments.transition(
            payment_id, session_id, from_states, "checkout_committing"
        )
        try:
            address_data = json.loads(payment["shipping_address_json"])
            customer_id = payment["customer_id"]
            customer = await self.store.call(lambda c: c.customers.get(customer_id))
            if customer is None:
                raise RuntimeError("payment customer no longer exists")
            checkout_result = await self._placed_order(payment["cart_id"], correlation_id)
            if checkout_result is None:
                checkout_result = await self.commit_cart(
                    session_id=session_id,
                    cart_id=payment["cart_id"],
                    address=build_cart_address(customer.email, **address_data),
                    correlation_id=correlation_id,
                    paid_cart_digest=payment["cart_digest"],
                    stablecoin_payment_id=payment_id,
                )
            payment = await self.stablecoin_payments.transition(
                payment_id,
                session_id,
                # A duplicate request may have recorded the same order first.
                {"checkout_committing", "completed"},
                "completed",
                order_number=checkout_result["order_number"],
                checkout_receipt_json=json.dumps(
                    checkout_result["receipt"], sort_keys=True, separators=(",", ":")
                ),
                last_error=None,
            )
        except Exception as error:
            if resume and isinstance(error, HTTPException) and error.status_code == 503:
                # Too busy to commit just now, which says nothing about the payment.
                # It stays `checkout_committing` for the shopper's retry to re-enter
                # (and stale-commit recovery parks it if no retry comes); parking it
                # here could also park a commit another request is still finishing.
                raise
            await self.stablecoin_payments.transition(
                payment_id,
                session_id,
                {"checkout_committing"},
                "reconciliation_required",
                last_error=failure,
            )
            raise
        return payment, checkout_result

    async def _placed_order(self, cart_id: str, correlation_id: str) -> dict[str, Any] | None:
        """The order a stablecoin payment's cart already became, or ``None``.

        An earlier attempt can place the order and fail before recording it. No quote
        is issued for a completed cart and no other rail can commit a cart a settled
        transfer stands against, so a completed cart here is this payment's own order.
        It is read back from the kernel, which replays the receipt; checking stock
        again would count the order's own units against it.
        """

        def read_cart(c: Any) -> Any:
            return c.carts.get(cart_id)

        async with self.storefront.cart_guard(cart_id):
            cart = await self.store.call(read_cart)
            if cart is None or str(cart.status).lower() != "completed":
                return None
            receipt = await self.kernel.execute(
                "checkout.commit",
                {"cart_id": cart_id},
                idempotency_key=f"checkout-{cart_id}",
                correlation_id=correlation_id,
            )
        order_number = (receipt.result or {}).get("order_number")
        if not receipt.ok or not order_number:
            raise RuntimeError("the cart was checked out but its order could not be confirmed")
        return {"order_number": order_number, "receipt": receipt.model_dump(mode="json")}

    async def complete_card_payment(
        self, payment_id: str, *, correlation_id: str
    ) -> dict[str, Any]:
        """Commit the cart behind a card payment the provider has reported as paid.

        ``paid`` (or, for an operator's retry, ``paid_unfulfilled``) moves to
        ``committing`` and then ``completed``. If the host is momentarily too busy to
        commit, the payment goes back to ``paid`` and the 503 propagates, so the
        provider's webhook is retried. Any other failure -- the stock went, the cart
        changed, the session is gone -- parks it in ``paid_unfulfilled`` with the
        reason, for the operator to refund or retry, and returns that record. Money is
        never left in ``committing`` and never becomes an order it was not paid for.
        """
        came_from = (await self.card_payments.get(payment_id))["state"]
        payment = await self.card_payments.transition(
            payment_id, {"paid", "paid_unfulfilled"}, "committing"
        )
        try:
            cart_id = payment["cart_id"]

            def read_cart(c: Any) -> Any:
                return c.carts.get(cart_id)

            cart = await self.store.call(read_cart)
            if cart is None or str(cart.status).lower() == "completed":
                # Replaying that commit would hand this payment someone else's order.
                raise RuntimeError("this cart was already checked out; the payment has no order")
            address_data = json.loads(payment["shipping_address_json"])
            customer_id = payment["customer_id"]
            customer = await self.store.call(lambda c: c.customers.get(customer_id))
            if customer is None:
                raise RuntimeError("payment customer no longer exists")
            checkout_result = await self.commit_cart(
                session_id=payment["session_id"],
                cart_id=cart_id,
                address=build_cart_address(customer.email, **address_data),
                correlation_id=correlation_id,
                paid_cart_digest=payment["cart_digest"],
                card_payment_id=payment_id,
            )
        except HTTPException as error:
            if error.status_code == 503:
                # Back to where it was: a webhook's `paid` is retried by the provider,
                # an operator's `paid_unfulfilled` stays in their queue.
                await self.card_payments.transition(payment_id, {"committing"}, came_from)
                raise
            return await self._park_card_payment(payment_id, error.detail)
        except KeyError:
            return await self._park_card_payment(
                payment_id, "the shopping session no longer exists"
            )
        except Exception as error:
            return await self._park_card_payment(payment_id, error)
        return await self.card_payments.transition(
            payment_id,
            {"committing"},
            "completed",
            order_number=checkout_result["order_number"],
            checkout_receipt_json=json.dumps(
                checkout_result["receipt"], sort_keys=True, separators=(",", ":")
            ),
            last_error=None,
        )

    async def recover_stranded_card_payments(self, store_id: str, *, correlation_id: str) -> None:
        """Settle card payments whose commit the host did not live to finish.

        A payment still ``committing`` long after a commit could take was abandoned
        between claiming it and recording the outcome. Whether its order exists is
        read from the cart: a completed cart was committed, and the kernel replays
        that commit's receipt for the same idempotency key, so the payment is marked
        ``completed`` against the order it already has. Otherwise no order was placed
        and the payment is parked for the operator to retry or refund. Either way the
        money stops being invisible.
        """
        for payment_id in await self.card_payments.stranded(store_id, "paid", PAID_STALE_SECONDS):
            # The provider reported it, the host was too busy to commit, and the
            # provider has stopped retrying. The operator can retry or refund it.
            try:
                await self.card_payments.transition(
                    payment_id,
                    {"paid"},
                    "paid_unfulfilled",
                    last_error="paid but not ordered: the order was never attempted",
                )
            except PaymentConflict:
                continue
        for payment_id in await self.card_payments.stranded(
            store_id, "committing", COMMIT_STALE_SECONDS
        ):
            try:
                await self._recover_stranded_commit(payment_id, correlation_id)
            except PaymentConflict:
                continue  # another request settled it first
            except Exception:
                # One payment that cannot be recovered must not hide the others.
                logger.exception("card payment %s could not be recovered", payment_id)

    async def _recover_stranded_commit(self, payment_id: str, correlation_id: str) -> None:
        payment = await self.card_payments.get(payment_id)
        cart_id = payment["cart_id"]

        def read_cart(c: Any) -> Any:
            return c.carts.get(cart_id)

        # Under the cart's guard: a commit still running holds it, and is not judged
        # until it has finished.
        async with self.storefront.cart_guard(cart_id):
            cart = await self.store.call(read_cart)
            if cart is None or str(cart.status).lower() != "completed":
                await self._park_card_payment(
                    payment_id, "the host stopped before the order was placed"
                )
                return
            # No other rail can have completed this cart while the payment was in
            # flight (`commit_cart` refuses), so the completed cart is this payment's.
            receipt = await self.kernel.execute(
                "checkout.commit",
                {"cart_id": cart_id},
                idempotency_key=f"checkout-{cart_id}",
                correlation_id=correlation_id,
            )
        order_number = (receipt.result or {}).get("order_number")
        if not receipt.ok or not order_number:
            await self._park_card_payment(
                payment_id,
                "the cart was checked out but its order could not be confirmed: "
                f"{receipt.error_message or receipt.status}",
            )
            return
        await self.card_payments.transition(
            payment_id,
            {"committing"},
            "completed",
            order_number=order_number,
            checkout_receipt_json=json.dumps(
                receipt.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
            ),
            last_error=None,
        )
        logger.warning("card payment %s recovered as completed", payment_id)

    async def _park_card_payment(self, payment_id: str, reason: Any) -> dict[str, Any]:
        if isinstance(reason, dict):
            reason = reason.get("error_message") or reason.get("error_code") or reason
        logger.warning("card payment %s paid but not fulfilled: %s", payment_id, reason)
        return await self.card_payments.transition(
            payment_id,
            {"committing"},
            "paid_unfulfilled",
            last_error=f"paid but not ordered: {reason}"[:500],
        )

    # -- Chat turns -----------------------------------------------------------------

    async def claim_chat[StateT: BaseModel](
        self, registry: SessionRegistry[StateT], session_id: str
    ) -> ClaimedChat[StateT]:
        try:
            return await registry.claim(session_id)
        except ChatTurnBusy as error:
            raise HTTPException(
                status_code=409, detail="another chat turn is in progress"
            ) from error

    def stream_chat_turn[StateT: BaseModel](
        self,
        role: Literal["shopping", "merchant"],
        registry: SessionRegistry[StateT],
        claimed: ClaimedChat[StateT],
        events: Callable[[], AsyncIterator[AgentEvent]],
        *,
        message: str,
        request_id: str,
        enrich: Callable[[AgentEvent], Awaitable[AgentEvent]] | None = None,
        after_turn: Callable[[], None] | None = None,
    ) -> StreamingResponse:
        """One SSE turn: append the user message, stream the agent under the turn
        lease, apply the last-mile response policy, then persist and release.

        ``events`` is a factory so the agent generator is created only after the user
        message is on the transcript. ``enrich`` runs per event (the merchant attaches
        change evidence); ``after_turn`` runs once the agent is done, before persistence.
        """
        chat = claimed.session

        async def event_stream() -> AsyncIterator[str]:
            try:
                chat.messages.append({"role": "user", "content": message})
                policy = TurnResponsePolicy(role, message)
                try:
                    async for event in registry.stream(claimed, events()):
                        if enrich is not None:
                            event = await enrich(event)
                        for checked in policy.accept(event):
                            yield to_sse(checked)
                    for checked in policy.flush():
                        yield to_sse(checked)
                    if policy.rewritten:
                        replace_latest_assistant_text(chat.messages, policy.final_text)
                        self.metrics.policy_rewrite(role)
                        logger.warning(
                            "response policy rewrote role=%s request_id=%s", role, request_id
                        )
                finally:
                    if after_turn is not None:
                        after_turn()
            finally:
                await registry.finish(claimed)

        return StreamingResponse(event_stream(), media_type="text/event-stream")


def build_cart_address(email: str | None, **fields: Any) -> CartAddress:
    """Construct the engine's ``CartAddress``.

    The binding's ``.pyi`` declares the class without an ``__init__``, so a direct
    keyword construction is a type error even though the runtime accepts exactly these
    fields. Funnel every construction through here so that stub gap is one line.
    """
    return CartAddress(email=email, **fields)  # type: ignore[call-arg]


def _session_id(x_session_id: str | None) -> str:
    if not x_session_id:
        raise HTTPException(status_code=401, detail="missing X-Session-Id")
    return x_session_id


# ``engine_backend.apply`` records one of two evidence shapes at apply time: a sealed
# kernel receipt id for a governed write, or an activity-log id for one it only logged.
# ``engine_backend.staging`` persists that as a structured ``Evidence`` list alongside
# the change, keyed by ``change_id`` -- never inferred from ``guardrail_notes`` prose, so
# a wording change to a note cannot make evidence disappear from the portal.
async def _with_change_evidence(store: EngineStore, event: AgentEvent) -> AgentEvent:
    if event.type != "change_update":
        return event
    change = dict(event.data.get("change") or {})
    # Two reasons to hand the event straight back. A change dict with no `change_id` is
    # nothing this can look up, and raising here would break the SSE stream mid-turn
    # rather than drop one field. And evidence only exists for an *applied* change --
    # `apply.apply_change` is what produces it -- so a staged or discarded change would
    # cost a database read per event to learn it has none.
    change_id = change.get("change_id")
    if change_id is None or change.get("status") != ChangeStatus.APPLIED.value:
        return event
    evidence = await load_evidence(store, change_id)
    change["evidence"] = [item.model_dump() for item in evidence]
    return AgentEvent(type=event.type, data={**event.data, "change": change})
