"""A product the merchant has paused is not for sale.

The merchant agent can stage "pause this listing" and the operator can apply it. Before
this, the status changed in the engine and nothing on the shopper's side read it: a
paused product was still found, still added to bags, and still sold.

A product is for sale when the engine has it ``active`` and the merchant has not paused
it. The engine creates products as ``draft`` and sells only ``active`` ones; seeding
publishes what it creates.
"""

import asyncio

import pytest
from fastapi.testclient import TestClient

from host.app import create_app

SKU = "TENT-RIDGE-TAN"
OTHER = "FILTER-CLEAR-1"


@pytest.fixture
def client(engine_db) -> TestClient:
    return TestClient(create_app(engine_db("store.db")))


def _shopper(client) -> dict[str, str]:
    return {"X-Session-Id": client.post("/shopping/session").json()["session_id"]}


def _set_status(client, sku: str, status: str) -> None:
    """What applying a staged pause or reactivation does (`apply._apply_status_change`)."""
    from engine_backend.catalog import set_paused

    store = client.app.state.context.store
    product_id = store.commerce.products.get_variant_by_sku(sku).product_id
    asyncio.run(set_paused(store, product_id, status == "paused"))


def _new_draft(client, sku: str = "DRAFT-1") -> str:
    """A product as the engine creates it: a draft, with stock, never published."""
    from stateset_embedded import CreateProductVariantInput

    commerce = client.app.state.context.store.commerce
    commerce.products.create(
        name="Unpublished thing",
        description="Not announced yet.",
        variants=[CreateProductVariantInput(sku=sku, price=10.0, name="Default")],
    )
    commerce.inventory.create_item(sku=sku, name="Unpublished thing", initial_quantity=5)
    return sku


def _add(client, headers, sku=SKU):
    return client.post(
        "/shopping/cart/add", headers=headers, json={"product_id": sku, "quantity": 1}
    )


def _search(client, headers, query: str) -> list[str]:
    context = client.app.state.context
    session = context.bound_shopping_context(headers["X-Session-Id"])
    return [
        product.title
        for product in asyncio.run(context.storefront.search_products(session, query, None, 20))
    ]


def test_a_paused_product_cannot_be_added_to_a_bag(client):
    headers = _shopper(client)
    _set_status(client, SKU, "paused")

    refused = _add(client, headers)

    assert refused.status_code == 409
    assert refused.json()["detail"]["error_code"] == "product.unavailable"
    assert _add(client, headers, OTHER).status_code == 200


def test_the_assistants_search_does_not_find_a_paused_product(client):
    headers = _shopper(client)
    assert any("Ridgeline" in title for title in _search(client, headers, "tent"))

    _set_status(client, SKU, "paused")

    assert not any("Ridgeline" in title for title in _search(client, headers, "tent"))
    assert _search(client, headers, "filter"), "other products are still found"


def test_the_assistant_cannot_add_a_paused_product_either(client):
    headers = _shopper(client)
    context = client.app.state.context
    session = context.bound_shopping_context(headers["X-Session-Id"])
    _set_status(client, SKU, "paused")

    cart = asyncio.run(context.storefront.add_to_cart(session, SKU, 1))

    assert cart.items == []


def test_a_product_paused_while_in_a_bag_cannot_be_bought(client):
    headers = _shopper(client)
    assert _add(client, headers).status_code == 200
    _set_status(client, SKU, "paused")

    refused = client.post("/shopping/checkout", headers=headers)

    assert refused.status_code == 409
    assert refused.json()["detail"]["error_code"] == "cart.unavailable_product"
    assert SKU in refused.json()["detail"]["error_message"]


def test_reactivating_a_product_puts_it_back_on_sale(client):
    headers = _shopper(client)
    _set_status(client, SKU, "paused")
    assert _add(client, headers).status_code == 409

    _set_status(client, SKU, "active")

    assert _add(client, headers).status_code == 200
    assert client.post("/shopping/checkout", headers=headers).status_code == 200


def test_a_draft_is_not_for_sale(client):
    """The engine sells only `active` products, and so does the storefront."""
    headers = _shopper(client)
    sku = _new_draft(client)

    refused = _add(client, headers, sku)

    assert refused.status_code == 409
    assert refused.json()["detail"]["error_code"] == "product.unavailable"
    assert not _search(client, headers, "unpublished")


def test_a_pause_leaves_the_engines_status_alone(client):
    """The engine refuses to unpublish a product that open orders still reference, and
    a merchant must be able to stop selling one at any time, so a pause is the
    adapter's own flag."""
    _set_status(client, SKU, "paused")

    store = client.app.state.context.store
    product_id = store.commerce.products.get_variant_by_sku(SKU).product_id
    assert store.commerce.products.get(product_id).status == "active"


def test_the_assistant_is_told_a_paused_product_does_not_exist(client):
    headers = _shopper(client)
    context = client.app.state.context
    session = context.bound_shopping_context(headers["X-Session-Id"])
    assert asyncio.run(context.storefront.get_product_details(session, SKU)) is not None

    _set_status(client, SKU, "paused")

    assert asyncio.run(context.storefront.get_product_details(session, SKU)) is None


def test_a_paused_product_is_not_listed_for_browsing(client):
    headers = _shopper(client)
    listing = client.get("/shopping/products", headers=headers)
    if listing.status_code == 404:
        pytest.skip("this build has no product listing route")
    _set_status(client, SKU, "paused")

    skus = [
        item["product"]["product_id"]
        for item in client.get("/shopping/products", headers=headers).json()["items"]
    ]

    assert SKU not in skus
    assert OTHER in skus


def test_a_quote_is_not_issued_for_a_bag_holding_a_paused_product(client):
    """Covered through the shared check: nobody is asked to pay for what is off sale."""
    headers = _shopper(client)
    assert _add(client, headers).status_code == 200
    _set_status(client, SKU, "paused")
    context = client.app.state.context
    cart_id = context.storefront.session_cart_id(headers["X-Session-Id"])

    with pytest.raises(Exception) as refused:
        asyncio.run(context.require_sellable(cart_id))

    assert refused.value.status_code == 409
    assert refused.value.detail["error_code"] == "cart.unavailable_product"


def test_a_variant_the_engine_has_withdrawn_is_not_offered(client):
    """The engine's own variant listing leaves inactive variants out, and it refuses to
    sell one; the direct read that stands in for that listing must agree."""
    headers = _shopper(client)
    store = client.app.state.context.store
    asyncio.run(store.write_sql("UPDATE product_variants SET is_active = 0 WHERE sku = ?", (SKU,)))

    session = client.app.state.context.bound_shopping_context(headers["X-Session-Id"])
    details = asyncio.run(
        client.app.state.context.storefront.get_product_details(session, "TENT-RIDGE-GRN")
    )
    family = asyncio.run(
        client.app.state.context.storefront.search_products(session, "ridgeline", None, 5)
    )

    assert details is not None, "the other variant is still sold"
    assert family and all(SKU != product.product_id for product in family)
    from engine_backend.catalog import catalog_rows

    assert SKU not in [row.variant.sku for row in asyncio.run(catalog_rows(store))]
