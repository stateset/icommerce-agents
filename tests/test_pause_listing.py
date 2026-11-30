"""Pausing a listing through the merchant agent's own path.

`stage_inventory_action(action="pause")` used to write the status ``paused`` straight
into the engine's products table. The engine knows ``draft``, ``active`` and
``archived``; it cannot read ``paused`` back, so after one applied pause every call that
lists or reads products raised, for shoppers and the merchant alike. A pause is now the
adapter's own flag beside the listing's merchandising, and the engine's status is only
written through its own ``products.update``.
"""

import sqlite3

import pytest
from merchant_agent.changes import ChangeNotApplicable
from merchant_agent.types import ChangeStatus, InventoryActionItem, MerchantSessionContext
from shopping_agent.types import ShoppingSessionContext

from engine_backend.merchant import EngineMerchant
from engine_backend.store import EngineStore
from engine_backend.storefront import EngineStorefront

SKU = "TENT-RIDGE-TAN"
OPERATOR = "user:acme-operator"


def merchant_session(store) -> MerchantSessionContext:
    return MerchantSessionContext(session_id="m", merchant_id=store.store_id, operator=OPERATOR)


def shopper() -> ShoppingSessionContext:
    return ShoppingSessionContext(session_id="s", user_id="shopper")


async def _act(backend, store, action: str, listing_id: str = SKU):
    change = await backend.stage_inventory_action(
        merchant_session(store), [InventoryActionItem(listing_id=listing_id, action=action)]
    )
    backend.approve(change.change_id, OPERATOR)
    applied = await backend.apply_change(merchant_session(store), change.change_id)
    assert applied.status is ChangeStatus.APPLIED
    return change


async def test_an_applied_pause_leaves_the_catalog_readable(store, kernel):
    backend = EngineMerchant(store, kernel)

    await _act(backend, store, "pause")

    assert store.commerce.products.list(), "the engine can still list products"
    storefront = EngineStorefront(store)
    found = await storefront.search_products(shopper(), "", None, 50)
    assert found and not any("Ridgeline" in product.title for product in found)


async def test_the_merchant_still_sees_a_paused_listing_and_can_reactivate_it(store, kernel):
    backend = EngineMerchant(store, kernel)
    paused = await _act(backend, store, "pause")
    assert [(item.field, item.after) for item in paused.items] == [("status", "paused")]

    listing = await backend.get_listing(merchant_session(store), SKU)
    assert listing is not None and listing.status == "paused"
    listed = await backend.search_listings(merchant_session(store), "ridgeline")
    assert listed, "a paused listing is still the merchant's to find"

    reactivated = await _act(backend, store, "activate")
    assert [(item.before, item.after) for item in reactivated.items] == [("paused", "active")]

    listing = await backend.get_listing(merchant_session(store), SKU)
    assert listing is not None and listing.status == "active"
    found = await EngineStorefront(store).search_products(shopper(), "ridgeline", None, 10)
    assert found, "back on sale"


async def test_a_pause_staged_before_someone_else_paused_it_is_refused_as_stale(store, kernel):
    backend = EngineMerchant(store, kernel)
    stale = await backend.stage_inventory_action(
        merchant_session(store), [InventoryActionItem(listing_id=SKU, action="pause")]
    )
    await _act(backend, store, "pause")
    backend.approve(stale.change_id, OPERATOR)

    with pytest.raises(ChangeNotApplicable, match="status changed since this change was staged"):
        await backend.apply_change(merchant_session(store), stale.change_id)


def test_a_store_broken_by_the_old_pause_is_repaired_when_it_is_opened(engine_db):
    path = engine_db("broken.db")
    store = EngineStore(path)
    product_id = store.commerce.products.get_variant_by_sku(SKU).product_id
    del store
    with sqlite3.connect(path) as connection:
        connection.execute("UPDATE products SET status = 'paused' WHERE id = ?", (product_id,))

    reopened = EngineStore(path)

    assert reopened.commerce.products.get(product_id).status == "archived"
    assert reopened.commerce.products.list()


async def test_a_listing_update_can_name_a_listing_by_its_sku(store, kernel):
    """Single-variant listings are known to the merchant agent by SKU. Resolving one
    used to raise "Invalid UUID" instead of finding it, so no such update could be
    staged at all."""
    backend = EngineMerchant(store, kernel)
    sku = "FILTER-CLEAR-1"

    change = await backend.stage_listing_update(
        merchant_session(store), sku, {"description": "Pumps a litre a minute. Field-cleanable."}
    )
    backend.approve(change.change_id, OPERATOR)
    applied = await backend.apply_change(merchant_session(store), change.change_id)

    assert applied.status is ChangeStatus.APPLIED
    product_id = store.commerce.products.get_variant_by_sku(sku).product_id
    assert store.commerce.products.get(product_id).description == (
        "Pumps a litre a minute. Field-cleanable."
    )


async def test_an_unknown_listing_is_refused_not_crashed_on(store, kernel):
    backend = EngineMerchant(store, kernel)

    with pytest.raises(ChangeNotApplicable, match="no listing with id"):
        await backend.stage_inventory_action(
            merchant_session(store), [InventoryActionItem(listing_id="NOT-A-SKU", action="pause")]
        )


async def test_a_product_with_open_orders_can_be_paused(store, kernel):
    """The seeded tent has an open order and a reservation; the engine would refuse to
    unpublish it."""
    backend = EngineMerchant(store, kernel)
    with pytest.raises(RuntimeError, match="cannot unpublish"):
        product_id = store.commerce.products.get_variant_by_sku("TENT-RIDGE-GRN").product_id
        store.commerce.products.update(product_id, status="draft")

    await _act(backend, store, "pause", "TENT-RIDGE-GRN")

    listing = await backend.get_listing(merchant_session(store), "TENT-RIDGE-GRN")
    assert listing is not None and listing.status == "paused"


async def test_activating_a_draft_publishes_it(store, kernel):
    from stateset_embedded import CreateProductVariantInput

    store.commerce.products.create(
        name="Unpublished thing",
        description="Not announced yet.",
        variants=[CreateProductVariantInput(sku="DRAFT-1", price=10.0, name="Default")],
    )
    store.commerce.inventory.create_item(
        sku="DRAFT-1", name="Unpublished thing", initial_quantity=5
    )
    backend = EngineMerchant(store, kernel)
    assert not await EngineStorefront(store).search_products(shopper(), "unpublished", None, 5)

    published = await _act(backend, store, "activate", "DRAFT-1")

    assert [(item.before, item.after) for item in published.items] == [("draft", "active")]
    assert await EngineStorefront(store).search_products(shopper(), "unpublished", None, 5)


def test_a_store_from_before_statuses_mattered_is_published_when_opened(engine_db):
    """Older versions left every product a draft and sold it anyway. The engine now
    sells only active products, so such a store would open with nothing for sale."""
    path = engine_db("old.db")
    store = EngineStore(path)
    del store
    with sqlite3.connect(path) as connection:
        connection.execute("UPDATE products SET status = 'draft'")
        connection.execute("DELETE FROM icommerce_agent_repairs")

    reopened = EngineStore(path)

    assert {product.status for product in reopened.commerce.products.list()} == {"active"}


def test_a_draft_in_a_store_that_has_published_products_stays_a_draft(engine_db):
    from stateset_embedded import CreateProductVariantInput

    path = engine_db("mixed.db")
    store = EngineStore(path)
    draft = store.commerce.products.create(
        name="Unpublished thing",
        description="Not announced yet.",
        variants=[CreateProductVariantInput(sku="DRAFT-1", price=10.0, name="Default")],
    )
    del store

    assert EngineStore(path).commerce.products.get(draft.id).status == "draft"


def test_an_old_store_that_already_had_one_active_product_is_still_published(engine_db):
    """Older versions wrote `active` when a merchant reactivated a listing, so a legacy
    store can hold one active product among drafts that were all on sale."""
    path = engine_db("legacy.db")
    store = EngineStore(path)
    keep = store.commerce.products.list()[0].id
    del store
    with sqlite3.connect(path) as connection:
        connection.execute("UPDATE products SET status = 'draft' WHERE id != ?", (keep,))
        connection.execute("DELETE FROM icommerce_agent_repairs")

    reopened = EngineStore(path)

    assert {product.status for product in reopened.commerce.products.list()} == {"active"}
