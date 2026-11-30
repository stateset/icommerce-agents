"""``StorefrontBackend`` over the engine.

The id convention: a purchasable record's ``product_id`` is the engine variant SKU; a
family's ``product_id`` is the engine product id. The engine's cart item exposes only
``sku``, so SKU is the only key that makes ``update_cart_item`` and ``remove_from_cart``
resolvable, and it keeps provenance ids stable across turns for upstream's cart gate.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from shopping_agent.backend import StorefrontBackend
from shopping_agent.types import (
    Cart,
    CartItem,
    CheckoutHandoff,
    Disclosure,
    FulfillmentOption,
    Order,
    OrderItem,
    OrderStatus,
    Policy,
    Product,
    ProductDetails,
    SearchFilters,
    ShoppingSessionContext,
    UserPreferences,
)
from stateset_embedded import AddCartItemInput, Commerce, ProductVariant
from stateset_embedded import Order as EngineOrder
from stateset_embedded import Product as EngineProduct

from engine_backend import content, money
from engine_backend.catalog import (
    CatalogRow,
    Merchandising,
    catalog_rows,
    list_variants,
    on_sale,
    read_merchandising,
    sku_on_sale,
)
from engine_backend.listings import (
    FamilyResolution,
    ListingShape,
    VariantResolution,
    family_shape,
    resolve_family_or_variant,
)
from engine_backend.listings import shape as _shape_variant
from engine_backend.listings import title as _listing_title
from engine_backend.search import search as engine_search
from engine_backend.store import EngineStore
from engine_backend.turn_locks import TurnLocks

_STATUS_MAP: dict[str, OrderStatus] = {
    "pending": OrderStatus.PROCESSING,
    "processing": OrderStatus.PROCESSING,
    "paid": OrderStatus.PROCESSING,
    "shipped": OrderStatus.SHIPPED,
    "out_for_delivery": OrderStatus.OUT_FOR_DELIVERY,
    "delivered": OrderStatus.DELIVERED,
    "delayed": OrderStatus.DELAYED,
    "cancelled": OrderStatus.CANCELLED,
    "canceled": OrderStatus.CANCELLED,
    "return_initiated": OrderStatus.RETURN_INITIATED,
    "refunded": OrderStatus.REFUNDED,
}


def _to_order(order: EngineOrder) -> Order:
    tracking_url = (
        f"https://track.acme-supply.example/{order.tracking_number}"
        if order.tracking_number
        else None
    )
    return Order(
        order_id=order.id,
        status=_STATUS_MAP.get(order.status.lower(), OrderStatus.PROCESSING),
        placed_at=datetime.fromisoformat(order.created_at.replace("Z", "+00:00")),
        items=[
            OrderItem(
                product_id=item.sku,
                title=item.name,
                quantity=item.quantity,
                price=money.to_float(item.unit_price_exact),
            )
            for item in order.items
        ],
        total=money.to_float(order.total_amount_exact),
        currency=order.currency,
        tracking_url=tracking_url,
    )


def _to_product(listing_shape: ListingShape) -> Product:
    return Product(
        product_id=listing_shape.id,
        title=listing_shape.title,
        brand=listing_shape.merch.brand,
        price=listing_shape.price,
        rating=listing_shape.merch.rating,
        review_count=listing_shape.merch.review_count,
        image_url=listing_shape.merch.image_url,
        category=listing_shape.merch.category,
        labels=list(listing_shape.merch.labels),
        attributes=dict(listing_shape.merch.attributes),
        in_stock=listing_shape.in_stock,
        short_description=listing_shape.short_description,
        option_values=dict(listing_shape.option_values),
        options=dict(listing_shape.options),
        variant_of=listing_shape.variant_of,
    )


def to_product(
    row: CatalogRow, variant_count: int | None = None, variant_of: str | None = None
) -> Product:
    """A purchasable record for one variant: ``product_id`` is the SKU."""
    count = variant_count if variant_count is not None else 1
    return _to_product(_shape_variant(row, variant_count=count, variant_of=variant_of))


def to_family(
    product: EngineProduct,
    variants: list[ProductVariant],
    merch: Merchandising,
    rows: list[CatalogRow],
) -> Product:
    """The family record: ``product_id`` is the engine product id."""
    return _to_product(family_shape(product, variants, merch, rows))


class InventoryCommitBusy(RuntimeError):
    """Another worker held the inventory or a cart guard for longer than a caller waits."""


class EngineStorefront(StorefrontBackend):
    def __init__(
        self,
        store: EngineStore,
        checkout_base_url: str | None = None,
        max_quantity_per_item: int = 24,
    ) -> None:
        self.store = store
        self.checkout_base_url = checkout_base_url
        self.max_quantity_per_item = max_quantity_per_item
        self._cart_ids: dict[str, str] = {}
        self._commit_locks = TurnLocks(store.db_path)
        # How long a cart keeps the stock in it; 0 turns holds off.
        self.hold_seconds = max(0, int(os.getenv("ICOMMERCE_CART_HOLD_SECONDS", "1800")))

    # -- Catalog ------------------------------------------------------------------

    async def search_products(
        self,
        session: ShoppingSessionContext,
        query: str,
        filters: SearchFilters | None = None,
        limit: int = 8,
    ) -> list[Product]:
        rows = await engine_search(self.store, query, filters, limit)
        results: list[Product] = []
        # One catalog scan for the whole result set, not one per family result.
        every_row: list[CatalogRow] | None = None
        for row in rows:
            variants = await list_variants(self.store, row.product.id)
            if len(variants) > 1:
                if every_row is None:
                    every_row = await catalog_rows(self.store)
                all_rows = [r for r in every_row if r.product.id == row.product.id]
                results.append(to_family(row.product, variants, row.merch, all_rows))
            else:
                results.append(to_product(row, variant_count=1))
        return results

    async def get_product_details(
        self, session: ShoppingSessionContext, product_id: str
    ) -> ProductDetails | None:
        resolution = await resolve_family_or_variant(self.store, product_id)

        # A paused product does not exist as far as a shopper is concerned.
        if isinstance(resolution, FamilyResolution) and not on_sale(
            resolution.product, resolution.merch
        ):
            return None
        if isinstance(resolution, VariantResolution) and not on_sale(
            resolution.row.product, resolution.row.merch
        ):
            return None

        if isinstance(resolution, FamilyResolution):
            family = _to_product(
                family_shape(
                    resolution.product, resolution.variants, resolution.merch, resolution.rows
                )
            )
            variant_products = [
                to_product(r, variant_count=len(resolution.rows), variant_of=resolution.product.id)
                for r in resolution.rows
            ]
            return ProductDetails(
                **family.model_dump(),
                long_description=resolution.merch.long_description,
                specs=dict(resolution.merch.specs),
                review_highlights=list(resolution.merch.review_highlights),
                variants=variant_products,
            )

        if isinstance(resolution, VariantResolution):
            product = to_product(
                resolution.row,
                variant_count=resolution.variant_count,
                variant_of=resolution.row.product.id,
            )
            return ProductDetails(
                **product.model_dump(),
                long_description=resolution.row.merch.long_description,
                specs=dict(resolution.row.merch.specs),
                review_highlights=list(resolution.row.merch.review_highlights),
                variants=[],
            )

        return None

    # -- Cart ---------------------------------------------------------------------

    async def _cart_id(self, session: ShoppingSessionContext) -> str:
        cart_id = self._cart_ids.get(session.session_id) or self.store.session_cart_id(
            session.session_id
        )
        if cart_id is not None:
            self._cart_ids[session.session_id] = cart_id
            return cart_id

        # Tool calls in one turn may arrive concurrently. Re-check under a separate
        # initialization lock, or both calls can create a cart and split the session's
        # lines between two engine records.
        async with self.store.serialized(f"cart-init:{session.session_id}"):
            cart_id = self._cart_ids.get(session.session_id) or self.store.session_cart_id(
                session.session_id
            )
            if cart_id is not None:
                self._cart_ids[session.session_id] = cart_id
                return cart_id

            binding = self.store.binding(session.session_id)

            def body(c: Commerce) -> str:
                cart = c.carts.create(customer_id=binding.subject_id, currency="USD")
                return cart.id

            candidate = await self.store.write(session.session_id, body)
            cart_id = self.store.claim_session_cart(session.session_id, candidate)
            self._cart_ids[session.session_id] = cart_id
            return cart_id

    async def _to_cart(self, cart_id: str) -> Cart:
        items = await self.store.call(lambda c: c.carts.get_items(cart_id))

        skus = {item.sku for item in items}

        def resolve_variants(c: Commerce) -> dict[str, ProductVariant | None]:
            return {sku: c.products.get_variant_by_sku(sku) for sku in skus}

        variants_by_sku = await self.store.call(resolve_variants) if skus else {}

        product_ids = {v.product_id for v in variants_by_sku.values() if v is not None}
        merch_by_product = {
            product_id: await read_merchandising(self.store, product_id)
            for product_id in product_ids
        }

        cart_items: list[CartItem] = []
        for item in items:
            variant = variants_by_sku.get(item.sku)
            merch = merch_by_product.get(variant.product_id) if variant is not None else None
            merch = merch if merch is not None else Merchandising()
            option_values = merch.variant_options.get(item.sku, {}) if variant is not None else {}
            cart_items.append(
                CartItem(
                    product_id=item.sku,
                    title=item.name,
                    price=money.to_float(item.unit_price_exact),
                    quantity=item.quantity,
                    option_values=dict(option_values),
                    variant_of=variant.product_id if variant is not None else None,
                )
            )
        return Cart(items=cart_items)

    async def get_cart(self, session: ShoppingSessionContext) -> Cart:
        cart_id = await self._cart_id(session)
        return await self._to_cart(cart_id)

    @asynccontextmanager
    async def inventory_commit(self, *, wait_seconds: float = 10.0) -> AsyncIterator[None]:
        """Host-only: hold the one guard under which stock is checked and then committed.

        ``checkout.commit`` allocates stock without looking at how much there is, so a
        caller that checks first needs the check and the commit to be one step -- across
        every worker on this store file, not just this one. The in-process lock is taken
        first so tasks in one worker queue on the event loop; the ``flock`` behind it
        (a :class:`TurnLocks` on the same directory the store's own uses) is what
        another process honours. That lock is non-blocking, so it is polled, and a
        caller that cannot get it within ``wait_seconds`` gets
        :class:`InventoryCommitBusy` rather than committing unguarded.
        """
        async with self._guarded("inventory-commit", "inventory", wait_seconds):
            yield

    @asynccontextmanager
    async def cart_guard(self, cart_id: str, *, wait_seconds: float = 10.0) -> AsyncIterator[None]:
        """Hold one cart still: every edit takes this, and so does its checkout.

        The stock check reads the cart and ``checkout.commit`` reads it again, so an
        edit landing between the two would be committed unchecked. Edits arrive from
        the host's routes and from the agent's tools in an MCP process, which is why
        this is a file lock and not only an in-process one. Checkout and edits both take
        it before :meth:`inventory_commit`, so the order never inverts.
        """
        async with self._guarded(f"cart:{cart_id}", "cart", wait_seconds):
            yield

    @asynccontextmanager
    async def _guarded(self, key: str, role: str, wait_seconds: float) -> AsyncIterator[None]:
        async with self.store.serialized(key):
            owner = uuid4().hex
            loop = asyncio.get_running_loop()
            deadline = loop.time() + wait_seconds
            while not self._commit_locks.acquire(key, role, owner):
                if loop.time() >= deadline:
                    raise InventoryCommitBusy(f"{role} is held by another worker")
                await asyncio.sleep(0.02)
            try:
                yield
            finally:
                self._commit_locks.release(owner)

    async def browse(self) -> list[tuple[Product, str]]:
        """Host-only, not part of :class:`StorefrontBackend`: every purchasable variant
        as ``(product, exact price)``, for a storefront that lists the catalog itself.

        One record per variant, so every ``product_id`` is a SKU the cart accepts --
        unlike search, which returns a family record for a product with several
        variants and leaves choosing one to the conversation.
        """
        # what is on sale: a paused or unpublished product is not listed
        rows = [r for r in await catalog_rows(self.store) if on_sale(r.product, r.merch)]
        counts: dict[str, int] = {}
        for row in rows:
            counts[row.product.id] = counts.get(row.product.id, 0) + 1
        return [
            (
                to_product(row, variant_count=counts[row.product.id]),
                money.exact(row.variant.price_exact),
            )
            for row in rows
        ]

    # -- Cart holds ---------------------------------------------------------------
    #
    # `inventory.reserve` takes units out of what is available and refuses to take more
    # than there are, so a cart can hold its stock. Two things the engine leaves to the
    # caller: a hold past its expiry keeps holding until someone releases it, and
    # `checkout.commit` allocates the order's units on top of any hold, so a cart's own
    # hold is released immediately before its commit. Holds are found by reading the
    # engine's `inventory_reservations` table, which the binding has no list call for.

    def _holds(self, cart_id: str | None = None) -> list[tuple[str, str, int, bool]]:
        """``(reservation id, sku, quantity, lapsed)`` for pending cart holds."""
        sql = (
            "SELECT r.id, i.sku, r.quantity, r.expires_at FROM inventory_reservations r "
            "JOIN inventory_items i ON i.id = r.item_id "
            "WHERE r.reference_type = 'cart' AND r.status = 'pending'"
        )
        params: tuple[str, ...] = ()
        if cart_id is not None:
            sql += " AND r.reference_id = ?"
            params = (cart_id,)
        now = datetime.now(UTC)
        return [
            (
                str(row[0]),
                str(row[1]),
                int(float(row[2])),
                row[3] is not None and datetime.fromisoformat(row[3]) <= now,
            )
            for row in self.store.readonly_sql().execute(sql, params).fetchall()
        ]

    def _release_lapsed_holds(self, c: Commerce) -> None:
        for reservation_id, _, _, lapsed in self._holds():
            if lapsed:
                c.inventory.release_reservation(reservation_id)

    def _release_holds(self, c: Commerce, cart_id: str) -> None:
        for reservation_id, _, _, _ in self._holds(cart_id):
            c.inventory.release_reservation(reservation_id)

    def _rehold(self, c: Commerce, cart_id: str) -> None:
        """Replace the cart's holds with one per line, as far as stock allows."""
        self._release_lapsed_holds(c)
        self._release_holds(c, cart_id)
        if not self.hold_seconds:
            return
        for item in c.carts.get_items(cart_id):
            if c.inventory.get_stock(item.sku) is None:
                continue
            try:
                c.inventory.reserve(
                    item.sku, float(item.quantity), "cart", cart_id, self.hold_seconds
                )
            except RuntimeError as error:
                # Not enough free stock to hold this line. The line stays in the cart
                # and the stock check at checkout is what refuses it.
                if "Insufficient stock" not in str(error):
                    raise

    async def _hold_cart(self, cart_id: str) -> None:
        """After an edit, under the cart's guard: bring the cart's holds up to date.

        Taken under the inventory guard so a hold cannot claim units between another
        cart's stock check and its commit. A hold is a courtesy, not a condition of
        editing a cart, so a busy guard skips it and leaves the edit standing.
        """
        try:
            async with self.inventory_commit():
                await self.store.write("cart-holds", lambda c: self._rehold(c, cart_id))
        except InventoryCommitBusy:
            pass

    async def refresh_cart_holds(self, cart_id: str) -> None:
        """Host-only: restart the cart's hold timer, as an edit would. Used when a
        shopper leaves to pay, so the hold covers the time they are away."""
        async with self.cart_guard(cart_id):
            await self._hold_cart(cart_id)

    async def release_cart_holds(self, cart_id: str) -> None:
        """Host-only, for checkout, inside both guards: free this cart's own holds so the
        commit's allocation is not counted on top of them."""
        await self.store.write("cart-holds", lambda c: self._release_holds(c, cart_id))

    async def restore_cart_holds(self, cart_id: str) -> None:
        """Host-only, inside both guards: put the holds back after a commit that failed."""
        await self.store.write("cart-holds", lambda c: self._rehold(c, cart_id))

    async def is_on_sale(self, sku: str) -> bool:
        """Host-only: whether ``sku`` exists and its product is on sale."""
        return await sku_on_sale(self.store, sku)

    async def lines_off_sale(self, cart_id: str) -> list[str]:
        """Host-only: SKUs in the cart whose product went off sale after they were added."""
        items = await self.store.call(lambda c: c.carts.get_items(cart_id))
        return [item.sku for item in items if not await sku_on_sale(self.store, item.sku)]

    async def stock_shortfalls(self, cart_id: str) -> list[tuple[str, int, int]]:
        """Host-only, not part of :class:`StorefrontBackend`: ``(sku, quantity in the
        cart, quantity this cart can have)`` for every cart line asking for more than
        that. What a cart can have is what is free plus what it already holds; holds
        that have lapsed are released first so they stop counting against anyone. A SKU
        with no inventory item at all is not tracked by the engine and is left alone --
        there is no figure to compare against."""

        def body(c: Commerce) -> list[tuple[str, int, int]]:
            self._release_lapsed_holds(c)
            held: dict[str, int] = {}
            for _, sku, quantity, _ in self._holds(cart_id):
                held[sku] = held.get(sku, 0) + quantity
            short = []
            for item in c.carts.get_items(cart_id):
                stock = c.inventory.get_stock(item.sku)
                if stock is None:
                    continue
                reachable = int(stock.total_available) + held.get(item.sku, 0)
                if item.quantity > reachable:
                    short.append((item.sku, int(item.quantity), reachable))
            return short

        return await self.store.write("cart-holds", body)

    def session_cart_id(self, session_id: str) -> str | None:
        """Host-only, not part of :class:`StorefrontBackend`: the id of the cart *this
        session* created, or ``None`` when it has not created one yet.

        The host's checkout route needs the session's own cart, not the customer's
        latest one — every shopping session in this demo binds to the same seeded
        customer, so ``carts.for_customer(...)[-1]`` would let two concurrent sessions
        check out each other's cart. This mapping is the only record of which cart
        belongs to which session, and it is server-held, never a request or tool
        argument. The durable store mapping is authoritative; ``_cart_ids`` is only a
        process-local read cache."""
        cart_id = self._cart_ids.get(session_id) or self.store.session_cart_id(session_id)
        if cart_id is not None:
            self._cart_ids[session_id] = cart_id
        return cart_id

    async def cart_exact_totals(self, session: ShoppingSessionContext) -> dict[str, Any]:
        """Host-only, not part of :class:`StorefrontBackend`: the engine's own exact
        decimal totals for this cart, so a host route can hand the browser a figure the
        engine vouched for instead of one recomputed from ``float`` prices. Keyed by
        ``product_id`` (the engine's SKU, matching :meth:`_to_cart`'s cart items) rather
        than returned as a ``Cart``, since ``shopping_agent.types.Cart`` has no field for
        it."""
        cart_id = await self._cart_id(session)
        engine_cart = await self.store.call(lambda c: c.carts.get(cart_id))
        items = await self.store.call(lambda c: c.carts.get_items(cart_id))
        return {
            "subtotal_exact": engine_cart.subtotal_exact if engine_cart else None,
            "grand_total_exact": engine_cart.grand_total_exact if engine_cart else None,
            "line_totals_exact": {item.sku: item.total_exact for item in items},
        }

    async def _line_name(self, sku: str) -> str | None:
        """What a cart line for ``sku`` is called: the listing's title, the same string
        the catalog shows. The engine copies it onto the order, so a variant's bare
        name ("Tan") here would be all an order line said about what was bought."""
        variant = await self.store.call(lambda c: c.products.get_variant_by_sku(sku))
        if variant is None:
            return None
        product = await self.store.call(lambda c: c.products.get(variant.product_id))
        if product is None:
            return None
        siblings = await list_variants(self.store, variant.product_id)
        return _listing_title(product, variant, len(siblings))

    async def add_to_cart(
        self, session: ShoppingSessionContext, product_id: str, quantity: int
    ) -> Cart:
        cart_id = await self._cart_id(session)
        if not await sku_on_sale(self.store, product_id):
            # off sale: the same silent no-op as a SKU the store lacks
            return await self._to_cart(cart_id)
        line_name = await self._line_name(product_id)

        def body(c: Commerce) -> None:
            variant = c.products.get_variant_by_sku(product_id)
            if variant is None:
                return
            existing = next((i for i in c.carts.get_items(cart_id) if i.sku == product_id), None)
            if existing is not None:
                new_quantity = min(existing.quantity + max(1, quantity), self.max_quantity_per_item)
                c.carts.update_item(existing.id, quantity=new_quantity)
                return
            c.carts.add_item(
                cart_id,
                AddCartItemInput(
                    sku=variant.sku,
                    name=line_name or variant.name or variant.sku,
                    quantity=min(max(1, quantity), self.max_quantity_per_item),
                    unit_price=variant.price,
                    product_id=variant.product_id,
                    variant_id=variant.id,
                ),
            )

        async with self.cart_guard(cart_id):
            await self.store.write(session.session_id, body)
            await self._hold_cart(cart_id)
        return await self._to_cart(cart_id)

    async def update_cart_item(
        self, session: ShoppingSessionContext, product_id: str, quantity: int
    ) -> Cart:
        cart_id = await self._cart_id(session)

        def body(c: Commerce) -> None:
            existing = next((i for i in c.carts.get_items(cart_id) if i.sku == product_id), None)
            if existing is None:
                return
            c.carts.update_item(
                existing.id, quantity=min(max(1, quantity), self.max_quantity_per_item)
            )

        async with self.cart_guard(cart_id):
            await self.store.write(session.session_id, body)
            await self._hold_cart(cart_id)
        return await self._to_cart(cart_id)

    async def remove_from_cart(self, session: ShoppingSessionContext, product_id: str) -> Cart:
        cart_id = await self._cart_id(session)

        def body(c: Commerce) -> None:
            existing = next((i for i in c.carts.get_items(cart_id) if i.sku == product_id), None)
            if existing is None:
                return
            c.carts.remove_item(existing.id)

        async with self.cart_guard(cart_id):
            await self.store.write(session.session_id, body)
            await self._hold_cart(cart_id)
        return await self._to_cart(cart_id)

    # -- Customer context ---------------------------------------------------------

    async def get_preferences(self, session: ShoppingSessionContext) -> UserPreferences:
        binding = self.store.binding(session.session_id)
        customer = await self.store.call(lambda c: c.customers.get(binding.subject_id))
        display_name = None
        if customer is not None:
            display_name = (
                " ".join(part for part in (customer.first_name, customer.last_name) if part) or None
            )
        return UserPreferences(user_id=session.user_id, display_name=display_name)

    # -- Orders and policies --------------------------------------------------------

    async def get_orders(self, session: ShoppingSessionContext, limit: int = 5) -> list[Order]:
        binding = self.store.binding(session.session_id)
        orders = await self.store.call(lambda c: c.orders.list())
        mine = [o for o in orders if o.customer_id == binding.subject_id]
        mine.sort(key=lambda o: o.created_at, reverse=True)
        return [_to_order(o) for o in mine[:limit]]

    async def get_order(self, session: ShoppingSessionContext, order_id: str) -> Order | None:
        binding = self.store.binding(session.session_id)
        order = await self.store.call(lambda c: c.orders.get(order_id))
        if order is None or order.customer_id != binding.subject_id:
            return None
        return _to_order(order)

    async def search_policies(self, session: ShoppingSessionContext, query: str) -> list[Policy]:
        return await content.find_policies(self.store, query)

    async def get_disclosure(
        self, session: ShoppingSessionContext, product_id: str
    ) -> Disclosure | None:
        return await content.find_disclosure(self.store, product_id)

    async def get_fulfillment_options(
        self, session: ShoppingSessionContext, product_ids: list[str]
    ) -> list[FulfillmentOption]:
        # The engine has no per-item shipping quote, so ``product_ids`` is not used:
        # rates come from the session's own cart, and a session with no cart yet gets
        # an empty list.
        cart_id = self._cart_ids.get(session.session_id) or self.store.session_cart_id(
            session.session_id
        )
        if cart_id is None:
            return []

        rates = await self.store.call(lambda c: c.carts.get_shipping_rates(cart_id))
        return [
            FulfillmentOption(
                method="shipping",
                eta=(
                    f"{rate.estimated_days} business day{'s' if rate.estimated_days != 1 else ''}"
                    if rate.estimated_days is not None
                    else (rate.description or rate.service)
                ),
                fee=money.to_float(str(rate.price)),
                location=f"{rate.carrier} {rate.service}",
            )
            for rate in rates
        ]

    async def checkout_handoff(
        self, session: ShoppingSessionContext, cart: Cart
    ) -> list[CheckoutHandoff]:
        if self.checkout_base_url is None:
            return []
        cart_id = await self._cart_id(session)
        return [CheckoutHandoff(url=f"{self.checkout_base_url}?cart={cart_id}")]
