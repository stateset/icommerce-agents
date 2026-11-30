"""The host's direct routes -- the ones a browser reaches without a model: cart edits,
checkout with an address, and the portal's approve / apply / discard / refund."""

import asyncio
import sqlite3

from fastapi.testclient import TestClient
from merchant_agent.types import PriceUpdateItem

from engine_backend import staging
from engine_backend.store import EngineStore
from host.app import create_app

SKU = "TENT-RIDGE-GRN"
OUT_OF_STOCK_SKU = "STOVE-TRAIL-1"


def client(tmp_path):
    return TestClient(create_app(str(tmp_path / "store.db")), raise_server_exceptions=False)


def shopper(c):
    return {"X-Session-Id": c.post("/shopping/session").json()["session_id"]}


def operator(c):
    return {"X-Session-Id": c.post("/merchant/session").json()["session_id"]}


def _add(c, headers, sku=SKU, quantity=1):
    return c.post(
        "/shopping/cart/add", json={"product_id": sku, "quantity": quantity}, headers=headers
    )


def _quantities(response):
    return {item["product_id"]: item["quantity"] for item in response.json()["items"]}


def _stage_price(tmp_path, new_price=199.00):
    """A staged change, put there the way a chat turn would: through staging itself, on
    a second handle to the same store file."""
    from merchant_agent.config import MerchantAgentConfig

    store = EngineStore(str(tmp_path / "store.db"))
    change = asyncio.run(
        staging.stage_price_update(
            store,
            MerchantAgentConfig(),
            "user:acme-operator",
            [PriceUpdateItem(listing_id="TENT-RIDGE-TAN", new_price=new_price)],
        )
    )
    return change.change_id


# -- Cart ---------------------------------------------------------------------------


def test_a_non_positive_quantity_is_a_422_not_a_500(tmp_path):
    c = client(tmp_path)
    headers = shopper(c)
    for quantity in (-3, 0):
        assert _add(c, headers, quantity=quantity).status_code == 422
    assert c.get("/shopping/cart", headers=headers).json()["items"] == []


def test_adding_an_unknown_product_is_a_404(tmp_path):
    c = client(tmp_path)
    assert _add(c, shopper(c), sku="NOPE-SKU").status_code == 404


def test_update_sets_the_quantity_and_zero_removes_the_line(tmp_path):
    c = client(tmp_path)
    headers = shopper(c)
    _add(c, headers)
    updated = c.post(
        "/shopping/cart/update", json={"product_id": SKU, "quantity": 3}, headers=headers
    )
    assert _quantities(updated) == {SKU: 3}
    emptied = c.post(
        "/shopping/cart/update", json={"product_id": SKU, "quantity": 0}, headers=headers
    )
    assert _quantities(emptied) == {}


def test_a_negative_update_is_a_422(tmp_path):
    c = client(tmp_path)
    headers = shopper(c)
    _add(c, headers)
    response = c.post(
        "/shopping/cart/update", json={"product_id": SKU, "quantity": -1}, headers=headers
    )
    assert response.status_code == 422


def test_remove_drops_the_line(tmp_path):
    c = client(tmp_path)
    headers = shopper(c)
    _add(c, headers)
    removed = c.post("/shopping/cart/remove", json={"product_id": SKU}, headers=headers)
    assert _quantities(removed) == {}


# -- Checkout -----------------------------------------------------------------------


def test_checkout_refuses_more_than_the_store_has(tmp_path):
    c = client(tmp_path)
    headers = shopper(c)
    _add(c, headers, sku=OUT_OF_STOCK_SKU, quantity=2)

    response = c.post("/shopping/checkout", headers=headers)

    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["error_code"] == "cart.insufficient_stock"
    assert OUT_OF_STOCK_SKU in detail["error_message"]
    assert c.get("/shopping/orders", headers=headers).json()["orders"] == [] or all(
        OUT_OF_STOCK_SKU not in [i["product_id"] for i in order["items"]]
        for order in c.get("/shopping/orders", headers=headers).json()["orders"]
    )
    # The cart is still this session's: fixing the quantity and trying again works.
    assert _quantities(c.get("/shopping/cart", headers=headers)) == {OUT_OF_STOCK_SKU: 2}


def test_checkout_records_the_address_it_was_given(tmp_path):
    c = client(tmp_path)
    headers = shopper(c)
    _add(c, headers)
    address = {
        "line1": "12 Ridge Road",
        "city": "Boulder",
        "state": "CO",
        "postal_code": "80301",
    }

    response = c.post("/shopping/checkout", json={"shipping_address": address}, headers=headers)

    assert response.status_code == 200
    order_number = response.json()["order_number"]
    connection = sqlite3.connect(str(tmp_path / "store.db"))
    try:
        row = connection.execute(
            "SELECT * FROM orders WHERE order_number = ?", (order_number,)
        ).fetchone()
    finally:
        connection.close()
    assert "12 Ridge Road" in " ".join(str(value) for value in row)


def test_an_address_missing_a_required_field_is_a_422(tmp_path):
    c = client(tmp_path)
    headers = shopper(c)
    _add(c, headers)
    response = c.post(
        "/shopping/checkout", json={"shipping_address": {"line1": "12 Ridge Road"}}, headers=headers
    )
    assert response.status_code == 422


# -- Portal: apply, discard ---------------------------------------------------------


def test_apply_over_http_refuses_an_unapproved_change(tmp_path):
    c = client(tmp_path)
    headers = operator(c)
    change_id = _stage_price(tmp_path)

    response = c.post(f"/merchant/changes/{change_id}/apply", headers=headers)

    assert response.status_code == 409
    assert "not been approved" in response.json()["detail"]


def test_an_approved_change_applies_over_http_and_carries_its_evidence(tmp_path):
    c = client(tmp_path)
    headers = operator(c)
    change_id = _stage_price(tmp_path)
    assert c.post(f"/merchant/changes/{change_id}/approve", headers=headers).status_code == 200

    response = c.post(f"/merchant/changes/{change_id}/apply", headers=headers)

    assert response.status_code == 200
    change = response.json()["change"]
    assert change["status"] == "applied"
    assert [e["kind"] for e in change["evidence"]] == ["activity_log"]
    assert c.post(f"/merchant/changes/{change_id}/apply", headers=headers).status_code == 409


def test_apply_and_discard_of_an_unknown_change_are_404s(tmp_path):
    c = client(tmp_path)
    headers = operator(c)
    for action in ("apply", "discard"):
        assert c.post(f"/merchant/changes/chg-nope/{action}", headers=headers).status_code == 404


def test_a_discarded_change_can_no_longer_be_applied_or_approved(tmp_path):
    c = client(tmp_path)
    headers = operator(c)
    change_id = _stage_price(tmp_path)
    c.post(f"/merchant/changes/{change_id}/approve", headers=headers)

    discarded = c.post(f"/merchant/changes/{change_id}/discard", headers=headers)

    assert discarded.json()["change"]["status"] == "discarded"
    assert c.post(f"/merchant/changes/{change_id}/apply", headers=headers).status_code == 409
    assert c.post(f"/merchant/changes/{change_id}/approve", headers=headers).status_code == 409
    assert c.get("/merchant/changes", headers=headers).json()["changes"] == []


def test_the_portal_routes_refuse_a_shopping_session(tmp_path):
    c = client(tmp_path)
    headers = shopper(c)
    assert c.get("/merchant/payments", headers=headers).status_code == 401
    assert c.post("/merchant/changes/chg-x/apply", headers=headers).status_code == 401
    assert (
        c.post(
            "/merchant/payments/p-x/refund", json={"amount": "1.00"}, headers=headers
        ).status_code
        == 401
    )


# -- Portal: refunds ----------------------------------------------------------------


def _a_payment(c, headers):
    return c.get("/merchant/payments", headers=headers).json()["payments"][0]


def test_payments_lists_what_was_captured(tmp_path):
    c = client(tmp_path)
    payment = _a_payment(c, operator(c))
    assert payment["payment_id"] and payment["amount_exact"] and payment["order_number"]


def test_a_refund_within_the_captured_amount_returns_a_sealed_receipt(tmp_path):
    c = client(tmp_path)
    headers = operator(c)
    payment = _a_payment(c, headers)

    response = c.post(
        f"/merchant/payments/{payment['payment_id']}/refund",
        json={"amount": "1.00", "reason": "goodwill"},
        headers=headers,
    )

    assert response.status_code == 200
    body = response.json()
    assert body["amount_exact"] == "1.00"
    assert body["receipt"]["status"] == "succeeded" and body["receipt"]["receipt_id"]


def test_a_refund_over_the_captured_amount_is_refused_by_the_engine_with_a_receipt(tmp_path):
    c = client(tmp_path)
    headers = operator(c)
    payment = _a_payment(c, headers)

    response = c.post(
        f"/merchant/payments/{payment['payment_id']}/refund",
        json={"amount": "10000.00"},
        headers=headers,
    )

    assert response.status_code == 422
    receipt = response.json()["receipt"]
    assert receipt["error_code"] == "commerce.refund.exceeds_captured"
    assert receipt["receipt_id"]


def test_an_amount_that_is_not_a_positive_finite_number_is_a_422(tmp_path):
    c = client(tmp_path)
    headers = operator(c)
    payment = _a_payment(c, headers)
    for amount in ("NaN", "Infinity", "-5", "0", "0.001", "ten", ""):
        response = c.post(
            f"/merchant/payments/{payment['payment_id']}/refund",
            json={"amount": amount},
            headers=headers,
        )
        assert response.status_code == 422, amount


def test_a_refund_of_an_unknown_payment_is_a_404(tmp_path):
    c = client(tmp_path)
    response = c.post(
        "/merchant/payments/pay-nope/refund", json={"amount": "1.00"}, headers=operator(c)
    )
    assert response.status_code == 404


async def test_two_checkouts_racing_for_the_last_units_cannot_both_complete(tmp_path):
    """Four tents in stock, two carts of three. The stock check and the commit have to
    be one step, or both carts pass the check before either order allocates."""
    import httpx

    app = create_app(str(tmp_path / "store.db"))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://host") as c:
        carts = []
        for _ in range(2):
            headers = {"X-Session-Id": (await c.post("/shopping/session")).json()["session_id"]}
            await c.post(
                "/shopping/cart/add",
                json={"product_id": "TENT-RIDGE-TAN", "quantity": 3},
                headers=headers,
            )
            carts.append(headers)

        responses = await asyncio.gather(
            *(c.post("/shopping/checkout", headers=headers) for headers in carts)
        )

    assert sorted(r.status_code for r in responses) == [200, 409]
