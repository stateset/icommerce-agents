"""The storefront can list what the store sells without the assistant.

Products used to reach the page only through a chat reply, so a deployment with no
model key had a bag and no way to put anything in it.
"""

from pathlib import Path

from fastapi.testclient import TestClient

from host.app import create_app

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "store.example.json"


def _client(engine_db) -> TestClient:
    return TestClient(create_app(engine_db("store.db")))


def _shopper(client) -> dict[str, str]:
    return {"X-Session-Id": client.post("/shopping/session").json()["session_id"]}


def _products(client, headers) -> list[dict]:
    response = client.get("/shopping/products", headers=headers)
    assert response.status_code == 200, response.text
    return [item["product"] for item in response.json()["items"]]


def test_every_listed_product_can_be_added_to_the_bag(engine_db):
    client = _client(engine_db)
    headers = _shopper(client)

    products = _products(client, headers)

    assert len(products) > 7, "one card per purchasable variant, not per family"
    for product in products:
        added = client.post(
            "/shopping/cart/add",
            headers=headers,
            json={"product_id": product["product_id"], "quantity": 1},
        )
        assert added.status_code == 200, product


def test_a_listing_carries_the_engines_exact_price_and_its_stock(engine_db):
    client = _client(engine_db)

    tent = next(
        p for p in _products(client, _shopper(client)) if p["product_id"] == "TENT-RIDGE-TAN"
    )

    assert tent["title"] == "Ridgeline 2-Person Tent (Tan)"
    assert tent["price_exact"] == "219.00"
    assert tent["price"] == 219.0
    assert tent["currency"] == "USD"
    assert tent["in_stock"] is True


def test_the_listing_needs_a_session_like_every_shopping_route(engine_db):
    assert _client(engine_db).get("/shopping/products").status_code in (400, 401)


def test_a_custom_store_lists_its_own_catalog_and_marks_what_is_sold_out(tmp_path, monkeypatch):
    monkeypatch.setenv("ICOMMERCE_STORE_FILE", str(EXAMPLE))
    client = TestClient(create_app(str(tmp_path / "custom.db")))

    products = {p["product_id"]: p for p in _products(client, _shopper(client))}

    assert "ESPRESSO-250G" in products
    assert not any(sku.startswith("TENT-") for sku in products)
    assert products["DRIPPER-WHT"]["in_stock"] is False
    assert products["ESPRESSO-250G"]["in_stock"] is True


def test_a_bag_line_and_its_order_carry_the_products_name_not_just_the_variants(engine_db):
    """A line added for the tan tent used to read "Tan", in the bag and on the order."""
    client = _client(engine_db)
    headers = _shopper(client)

    def add(sku):
        return client.post(
            "/shopping/cart/add", headers=headers, json={"product_id": sku, "quantity": 1}
        ).json()

    add("TENT-RIDGE-TAN")
    cart = add("FILTER-CLEAR-1")
    assert [item["title"] for item in cart["items"]] == [
        "Ridgeline 2-Person Tent (Tan)",
        "Clearwater Pump Filter",
    ]

    assert client.post("/shopping/checkout", headers=headers).status_code == 200
    newest = client.get("/shopping/orders", headers=headers).json()["orders"][0]
    assert sorted(item["title"] for item in newest["items"]) == [
        "Clearwater Pump Filter",
        "Ridgeline 2-Person Tent (Tan)",
    ]
