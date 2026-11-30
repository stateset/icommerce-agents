"""The shopping role's routes.

The rule this module exists to enforce: the model never completes an order. ``checkout``
(the agent tool) renders the cart and charges nothing; ``POST /shopping/checkout`` is
the only route that completes one, it goes through the governed ``checkout.commit``
kernel command, and no agent tool reaches it -- a human click is what does.
"""

from __future__ import annotations

import secrets
from collections.abc import AsyncIterator
from typing import Annotated, Any

from commerce_common.streaming import to_sse
from fastapi import APIRouter, Body, Header, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from shopping_agent.types import ShoppingSessionContext
from stateset_embedded import CartAddress

from .deployment import ChatTurnRequest, Deployment

_ROWAN_EMAIL = "rowan@example.invalid"

# The engine refuses a non-positive cart quantity with an exception, which would reach
# the browser as a 500; these bounds turn a bad body into a 422 before it gets there.
_MAX_LINE_QUANTITY = 10_000


class CartAddRequest(BaseModel):
    product_id: str
    quantity: int = Field(default=1, ge=1, le=_MAX_LINE_QUANTITY)


class CartUpdateRequest(BaseModel):
    product_id: str
    quantity: int = Field(ge=0, le=_MAX_LINE_QUANTITY)
    """``0`` removes the line."""


class CartRemoveRequest(BaseModel):
    product_id: str


class ShippingAddressInput(BaseModel):
    first_name: str | None = None
    last_name: str | None = None
    line1: str
    line2: str | None = None
    city: str
    state: str
    postal_code: str
    country: str = "US"


class CheckoutRequest(BaseModel):
    shipping_address: ShippingAddressInput | None = None


def build_router(d: Deployment) -> APIRouter:
    store, kernel, storefront = d.store, d.kernel, d.storefront
    shopping_agent, shopping_sessions = d.shopping_agent, d.shopping_sessions
    _bound_shopping_context = d.shopping_context
    router = APIRouter(prefix="")

    @router.post("/shopping/session")
    async def start_shopping_session() -> dict[str, str]:
        customer = await store.call(lambda c: c.customers.get_by_email(_ROWAN_EMAIL))
        session_id = secrets.token_urlsafe(24)
        store.bind(session_id, customer.id, "customer")
        shopping_sessions.start(session_id)
        return {"session_id": session_id}

    @router.post("/shopping/chat")
    async def shopping_chat(
        request: ChatTurnRequest, x_session_id: str | None = Header(default=None)
    ) -> StreamingResponse:
        session = _bound_shopping_context(x_session_id)
        chat = shopping_sessions.require(session.session_id)

        async def event_stream() -> AsyncIterator[str]:
            async with chat.turn_lock:
                chat.messages.append({"role": "user", "content": request.message})
                async for event in shopping_agent.stream_turn(chat.messages, session, chat.state):
                    yield to_sse(event)

        return StreamingResponse(event_stream(), media_type="text/event-stream")

    async def _cart_payload(session: ShoppingSessionContext, cart: Any) -> dict[str, Any]:
        payload = cart.model_dump(mode="json")
        # The engine's own exact decimal totals, not a figure recomputed from the
        # ``float`` prices above: the browser displays these as given, never multiplies.
        exact = await storefront.cart_exact_totals(session)
        for item in payload["items"]:
            item["total_exact"] = exact["line_totals_exact"].get(item["product_id"])
        payload["subtotal_exact"] = exact["subtotal_exact"]
        payload["grand_total_exact"] = exact["grand_total_exact"]
        return payload

    @router.post("/shopping/cart/add")
    async def shopping_cart_add(
        request: CartAddRequest, x_session_id: str | None = Header(default=None)
    ) -> dict[str, Any]:
        session = _bound_shopping_context(x_session_id)
        # `add_to_cart` is a silent no-op for a SKU the store does not have -- right for
        # the agent tool, whose provenance gate has already refused an unseen id, and
        # wrong for a direct route, where the caller would get a 200 and an unchanged cart.
        known = await store.call(lambda c: c.products.get_variant_by_sku(request.product_id))
        if known is None:
            raise HTTPException(
                status_code=404, detail=f"no product with id {request.product_id!r}"
            )
        cart = await storefront.add_to_cart(session, request.product_id, request.quantity)
        return await _cart_payload(session, cart)

    @router.post("/shopping/cart/update")
    async def shopping_cart_update(
        request: CartUpdateRequest, x_session_id: str | None = Header(default=None)
    ) -> dict[str, Any]:
        session = _bound_shopping_context(x_session_id)
        if request.quantity == 0:
            cart = await storefront.remove_from_cart(session, request.product_id)
        else:
            cart = await storefront.update_cart_item(session, request.product_id, request.quantity)
        return await _cart_payload(session, cart)

    @router.post("/shopping/cart/remove")
    async def shopping_cart_remove(
        request: CartRemoveRequest, x_session_id: str | None = Header(default=None)
    ) -> dict[str, Any]:
        session = _bound_shopping_context(x_session_id)
        cart = await storefront.remove_from_cart(session, request.product_id)
        return await _cart_payload(session, cart)

    @router.get("/shopping/cart")
    async def shopping_cart_read(x_session_id: str | None = Header(default=None)) -> dict[str, Any]:
        """A read: renders this session's own cart as it stands, no write involved.

        A session that has never added anything has no cart yet -- ``get_cart`` (via
        ``_cart_id``) would create one on first call, which is a write on a GET. Return
        an empty cart payload directly instead, without touching the store."""
        session = _bound_shopping_context(x_session_id)
        if storefront.session_cart_id(session.session_id) is None:
            return {
                "items": [],
                "currency": "USD",
                "subtotal_exact": None,
                "grand_total_exact": None,
            }
        cart = await storefront.get_cart(session)
        return await _cart_payload(session, cart)

    @router.get("/shopping/orders")
    async def shopping_orders(x_session_id: str | None = Header(default=None)) -> dict[str, Any]:
        """This session's own orders, each carrying the engine's own exact total --
        never a figure recomputed from the ``float`` total on the order itself."""
        session = _bound_shopping_context(x_session_id)
        payload = []
        for order, engine_order in await storefront.orders_with_source(session):
            item = order.model_dump(mode="json")
            item["total_exact"] = engine_order.total_amount_exact
            item["order_number"] = engine_order.order_number
            payload.append(item)
        return {"orders": payload}

    @router.post("/shopping/checkout")
    async def shopping_checkout(
        request: Annotated[CheckoutRequest | None, Body()] = None,
        x_session_id: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """The only route that completes an order. Reached by a human click, never by
        the model: no agent tool calls this. Governed by ``checkout.commit``.

        Accepts an optional ``shipping_address`` in the JSON body; when omitted (e.g.
        in keyless demo scripts), falls back to a fixed, fictional ACME Supply
        placeholder so the engine's checkout-readiness check is satisfied."""
        session = _bound_shopping_context(x_session_id)
        binding = store.binding(session.session_id)
        # This session's own cart, not the customer's most recent one: every shopping
        # session binds to the same seeded customer here, so picking the customer's last
        # cart would let two concurrent sessions check out each other's.
        cart_id = storefront.session_cart_id(session.session_id)
        if cart_id is None:
            raise HTTPException(status_code=409, detail="no cart to check out")
        customer = await store.call(lambda c: c.customers.get(binding.subject_id))
        addr = request.shipping_address if request is not None else None

        def set_address(c: Any) -> None:
            c.carts.set_shipping_address(
                cart_id,
                CartAddress(
                    first_name=(
                        addr.first_name if addr and addr.first_name else (customer.first_name or "")
                    ),
                    last_name=(
                        addr.last_name if addr and addr.last_name else (customer.last_name or "")
                    ),
                    company=None,
                    line1=(
                        addr.line1
                        if addr
                        else "1 Demo Placeholder Way (ACME Supply fictional address)"
                    ),
                    line2=addr.line2 if addr else None,
                    city=addr.city if addr else "Fictional",
                    state=addr.state if addr else "ZZ",
                    postal_code=addr.postal_code if addr else "00000",
                    country=addr.country if addr else "US",
                    phone=None,
                    email=customer.email,
                ),
            )

        await store.write(session.session_id, set_address)
        async with store.exclusive("checkout"):
            # `checkout.commit` does not look at stock, and there is no reservation flow in
            # this repo (docs/enforcement.md), so without this an order for more than the
            # store holds completes with a sealed receipt. Checked here, on the one route
            # that completes an order, rather than on every cart edit. The check and
            # the commit run as one step under `store.exclusive` -- the commit is what
            # allocates the stock, so two carts racing for the last units would otherwise
            # both pass the check before either order had taken them.
            short = await storefront.stock_shortfalls(cart_id)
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
            receipt = await kernel.execute(
                "checkout.commit", {"cart_id": cart_id}, idempotency_key=f"checkout-{cart_id}"
            )
        if not receipt.ok:
            raise HTTPException(
                status_code=422,
                detail={"error_code": receipt.error_code, "error_message": receipt.error_message},
            )
        storefront.clear_session_cart(session.session_id)
        result = receipt.result or {}
        return {
            "order_number": result.get("order_number"),
            "receipt": receipt.model_dump(mode="json"),
        }

    return router
