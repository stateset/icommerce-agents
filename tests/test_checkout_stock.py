"""``checkout.commit`` does not look at the stock ledger, and the engine's own cart
reservation call does not touch it either, so the host is the only thing between a
cart and an order for more than the store holds."""

import asyncio

import httpx
from fastapi.testclient import TestClient

from host.app import create_app

LOW_STOCK_SKU = "TENT-RIDGE-TAN"  # seeded with 4
OUT_OF_STOCK_SKU = "STOVE-TRAIL-1"  # seeded with 0


def client(engine_db):
    return TestClient(create_app(engine_db("store.db")))


def _shopper(c):
    return {"X-Session-Id": c.post("/shopping/session").json()["session_id"]}


def _add(c, headers, sku, quantity):
    return c.post(
        "/shopping/cart/add", json={"product_id": sku, "quantity": quantity}, headers=headers
    )


def test_checkout_refuses_a_cart_for_more_than_the_store_holds(engine_db):
    c = client(engine_db)
    headers = _shopper(c)
    assert _add(c, headers, OUT_OF_STOCK_SKU, 2).status_code == 200

    response = c.post("/shopping/checkout", headers=headers)

    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["error_code"] == "cart.insufficient_stock"
    assert OUT_OF_STOCK_SKU in detail["error_message"]
    assert c.get("/shopping/orders", headers=headers).json()["orders"] == [] or all(
        OUT_OF_STOCK_SKU not in {item["product_id"] for item in order["items"]}
        for order in c.get("/shopping/orders", headers=headers).json()["orders"]
    )
    # The cart is still this session's, so the shopper can fix it and try again.
    cart = c.get("/shopping/cart", headers=headers).json()
    assert [(i["product_id"], i["quantity"]) for i in cart["items"]] == [(OUT_OF_STOCK_SKU, 2)]


def test_stock_an_earlier_order_took_is_not_sold_again(engine_db):
    c = client(engine_db)
    first, second = _shopper(c), _shopper(c)
    _add(c, first, LOW_STOCK_SKU, 3)
    _add(c, second, LOW_STOCK_SKU, 3)

    assert c.post("/shopping/checkout", headers=first).status_code == 200
    assert c.post("/shopping/checkout", headers=second).status_code == 409


def test_a_cart_within_stock_still_checks_out(engine_db):
    c = client(engine_db)
    headers = _shopper(c)
    _add(c, headers, LOW_STOCK_SKU, 4)
    assert c.post("/shopping/checkout", headers=headers).status_code == 200


async def test_two_checkouts_racing_for_the_last_units_cannot_both_complete(engine_db):
    """Four in stock, two carts of three. The check and the commit have to be one step,
    or both carts pass the check before either order allocates."""
    app = create_app(engine_db("store.db"))
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://host") as c,
    ):
        carts = []
        for _ in range(2):
            headers = {"X-Session-Id": (await c.post("/shopping/session")).json()["session_id"]}
            await c.post(
                "/shopping/cart/add",
                json={"product_id": LOW_STOCK_SKU, "quantity": 3},
                headers=headers,
            )
            carts.append(headers)
        responses = await asyncio.gather(
            *(c.post("/shopping/checkout", headers=headers) for headers in carts)
        )

    assert sorted(r.status_code for r in responses) == [200, 409]


async def test_a_cart_edit_cannot_land_between_the_stock_check_and_the_commit(engine_db):
    """The check reads the cart and the commit reads it again. An add that lands in
    between would be committed without ever having been checked."""
    app = create_app(engine_db("store.db"))
    storefront = app.state.context.storefront
    checked, release = asyncio.Event(), asyncio.Event()
    original = storefront.stock_shortfalls

    async def paused_after_checking(cart_id):
        shortfalls = await original(cart_id)
        checked.set()
        await release.wait()
        return shortfalls

    storefront.stock_shortfalls = paused_after_checking
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://host") as c,
    ):
        headers = {"X-Session-Id": (await c.post("/shopping/session")).json()["session_id"]}
        add = {"product_id": LOW_STOCK_SKU, "quantity": 3}
        await c.post("/shopping/cart/add", json=add, headers=headers)
        checkout = asyncio.create_task(c.post("/shopping/checkout", headers=headers))
        await asyncio.wait_for(checked.wait(), 5)
        edit = asyncio.create_task(c.post("/shopping/cart/add", json=add, headers=headers))
        await asyncio.sleep(0.3)
        edit_landed_mid_checkout = edit.done()
        release.set()
        response = await checkout
        await edit

    assert not edit_landed_mid_checkout
    assert response.status_code == 200


def test_adding_a_product_the_store_does_not_have_is_a_404(engine_db):
    c = client(engine_db)
    headers = _shopper(c)
    response = _add(c, headers, "NOPE-SKU", 1)
    assert response.status_code == 404
    assert c.get("/shopping/cart", headers=headers).json()["items"] == []
