"""A product the merchant has paused is not for sale.

The merchant agent can stage "pause this listing" and the operator can apply it. Before
this, the status changed in the engine and nothing on the shopper's side read it: a
paused product was still found, still added to bags, and still sold.

Only ``paused`` takes a product off sale. The engine creates every product as
``draft``, the seeded store and every store file included, and those are what the store
sells; treating ``draft`` as unavailable would empty it.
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
    """What applying a staged status change writes (`apply._apply_status_change`)."""
    from engine_backend.catalog import engine_status

    store = client.app.state.context.store
    variant = store.commerce.products.get_variant_by_sku(sku)
    asyncio.run(
        store.write_sql(
            "UPDATE products SET status = ?, updated_at = datetime('now'), "
            "version = version + 1 WHERE id = ?",
            (engine_status(status), variant.product_id),
        )
    )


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


@pytest.mark.parametrize("status", ["draft", "active"])
def test_only_a_pause_takes_a_product_off_sale(client, status):
    headers = _shopper(client)
    _set_status(client, SKU, status)

    assert _add(client, headers).status_code == 200
    assert client.post("/shopping/checkout", headers=headers).status_code == 200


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
