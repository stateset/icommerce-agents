"""Stock in a cart is held for that cart. Without a hold, the last units can be bought
by someone else between "add to bag" and "pay", which for a stablecoin payment means
money that has moved for an order that cannot be placed."""

import asyncio
import time

import pytest
from fastapi.testclient import TestClient

from host.app import create_app

SKU = "TENT-RIDGE-TAN"  # seeded with 4


def _client(engine_db):
    return TestClient(create_app(engine_db("store.db")))


def _shopper(c):
    return {"X-Session-Id": c.post("/shopping/session").json()["session_id"]}


def _add(c, headers, quantity, sku=SKU):
    response = c.post(
        "/shopping/cart/add", json={"product_id": sku, "quantity": quantity}, headers=headers
    )
    assert response.status_code == 200
    return response


def _stock(c):
    stock = c.app.state.context.store.commerce.inventory.get_stock(SKU)
    return int(stock.total_allocated), int(stock.total_available)


def test_units_in_one_cart_cannot_be_bought_out_from_under_it(engine_db):
    c = _client(engine_db)
    first, second = _shopper(c), _shopper(c)
    _add(c, first, 3)
    assert _stock(c) == (3, 1)

    _add(c, second, 3)
    refused = c.post("/shopping/checkout", headers=second)
    bought = c.post("/shopping/checkout", headers=first)

    assert refused.status_code == 409
    assert refused.json()["detail"]["error_code"] == "cart.insufficient_stock"
    assert bought.status_code == 200


def test_buying_held_units_does_not_count_them_twice(engine_db):
    c = _client(engine_db)
    shopper = _shopper(c)
    _add(c, shopper, 4)

    assert c.post("/shopping/checkout", headers=shopper).status_code == 200
    assert _stock(c) == (4, 0)


def test_taking_units_out_of_a_cart_frees_them(engine_db):
    c = _client(engine_db)
    first, second = _shopper(c), _shopper(c)
    _add(c, first, 3)
    context = c.app.state.context
    session = context.bound_shopping_context(first["X-Session-Id"])
    asyncio.run(context.storefront.update_cart_item(session, SKU, 1))
    assert _stock(c) == (1, 3)

    _add(c, second, 3)
    assert c.post("/shopping/checkout", headers=second).status_code == 200

    asyncio.run(context.storefront.remove_from_cart(session, SKU))
    assert _stock(c) == (3, 1)  # only the order's units are still allocated


def test_a_hold_lapses_and_stops_blocking_other_shoppers(engine_db, monkeypatch):
    monkeypatch.setenv("ICOMMERCE_CART_HOLD_SECONDS", "1")
    c = _client(engine_db)
    first, second = _shopper(c), _shopper(c)
    _add(c, first, 3)
    time.sleep(1.6)

    _add(c, second, 3)
    assert c.post("/shopping/checkout", headers=second).status_code == 200
    late = c.post("/shopping/checkout", headers=first)
    assert late.status_code == 409


def test_a_cart_that_cannot_be_held_still_fills_and_is_refused_at_checkout(engine_db):
    """A hold is best effort: adding more than is free still works, as it always has,
    and the stock check at checkout is what refuses it."""
    c = _client(engine_db)
    shopper = _shopper(c)

    added = _add(c, shopper, 6)

    assert added.json()["items"][0]["quantity"] == 6
    assert _stock(c) == (0, 4)
    assert c.post("/shopping/checkout", headers=shopper).status_code == 409


def test_a_checkout_that_fails_keeps_its_hold(engine_db):
    c = _client(engine_db)
    shopper = _shopper(c)
    _add(c, shopper, 3)
    kernel = c.app.state.context.kernel
    execute = kernel.execute

    async def fail_once(*args, **kwargs):
        kernel.execute = execute
        raise RuntimeError("kernel unavailable")

    kernel.execute = fail_once
    with pytest.raises(RuntimeError, match="kernel unavailable"):
        c.post("/shopping/checkout", headers=shopper)

    assert _stock(c) == (3, 1)
    assert c.post("/shopping/checkout", headers=shopper).status_code == 200


def test_holds_can_be_switched_off(engine_db, monkeypatch):
    monkeypatch.setenv("ICOMMERCE_CART_HOLD_SECONDS", "0")
    c = _client(engine_db)
    _add(c, _shopper(c), 3)

    assert _stock(c) == (0, 4)
