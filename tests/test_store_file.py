"""`ICOMMERCE_STORE_FILE` replaces the fictional ACME catalog with the deployer's own
store. It is the first thing someone adapting this reference will touch, so a bad file
has to be refused with the reason, and a good one has to produce a store that sells."""

import json
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from engine_backend import content
from engine_backend.agent_config import merchant_agent_config, shopping_agent_config
from engine_backend.store_file import DEMO_SHOPPER_EMAIL, StoreFileError, load_store_file
from host.app import create_app

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "store.example.json"


def _write(tmp_path, document) -> Path:
    path = tmp_path / "store.json"
    path.write_text(json.dumps(document))
    return path


def _minimal(**overrides):
    document = {
        "products": [
            {"name": "Mug", "variants": [{"sku": "MUG-1", "name": "Standard", "price": "12.00"}]}
        ]
    }
    return document | overrides


def test_the_shipped_example_loads():
    store_file = load_store_file(EXAMPLE)

    assert store_file.brand_name == "Juniper Coffee Roasters"
    assert [variant.sku for product in store_file.products for variant in product.variants] == [
        "GUJI-250G",
        "GUJI-1KG",
        "ESPRESSO-250G",
        "DRIPPER-WHT",
    ]


@pytest.mark.parametrize(
    ("document", "expected"),
    [
        ({"products": []}, "products"),
        (_minimal(colour="blue"), "colour"),
        (
            {
                "products": [
                    {"name": "A", "variants": [{"sku": "X", "name": "1", "price": "1"}]},
                    {"name": "B", "variants": [{"sku": "X", "name": "1", "price": "2"}]},
                ]
            },
            "X",
        ),
        (
            {"products": [{"name": "A", "variants": [{"sku": "X", "name": "1", "price": "-1"}]}]},
            "price",
        ),
        (
            {
                "products": [
                    {
                        "name": "A",
                        "variants": [{"sku": "X", "name": "1", "price": "1", "stock": -3}],
                    }
                ]
            },
            "stock",
        ),
    ],
)
def test_a_bad_store_file_is_refused_with_the_reason(tmp_path, document, expected):
    path = _write(tmp_path, document)

    with pytest.raises(StoreFileError) as error:
        load_store_file(path)

    assert str(path) in str(error.value)
    assert expected in str(error.value)


def test_a_missing_or_unparseable_store_file_is_refused(tmp_path):
    with pytest.raises(StoreFileError, match="does not exist"):
        load_store_file(tmp_path / "nope.json")
    broken = tmp_path / "broken.json"
    broken.write_text("{not json")
    with pytest.raises(StoreFileError, match="not valid JSON"):
        load_store_file(broken)


@pytest.fixture
def custom_store(tmp_path, monkeypatch):
    """A host opened on a new database with the example store file configured."""
    monkeypatch.setenv("ICOMMERCE_STORE_FILE", str(EXAMPLE))
    return create_app(str(tmp_path / "custom.db"))


def test_the_store_holds_the_files_catalog_and_nothing_of_acmes(custom_store):
    commerce = custom_store.state.context.store.commerce

    variant = commerce.products.get_variant_by_sku("GUJI-1KG")
    assert variant is not None
    assert Decimal(variant.price_exact) == Decimal("62.00")
    assert int(commerce.inventory.get_stock("GUJI-1KG").total_available) == 6
    assert commerce.products.get_variant_by_sku("TENT-RIDGE-GRN") is None
    assert commerce.products.count() == 3
    assert commerce.orders.count() == 0


async def test_the_store_holds_the_files_policies_and_not_acmes(custom_store):
    store = custom_store.state.context.store

    titles = [policy.title for policy in await content.find_policies(store, "returns")]
    bodies = " ".join(policy.content for policy in await content.find_policies(store, "returns"))

    assert titles == ["Returns"]
    assert "Unopened coffee" in bodies
    assert "ACME" not in bodies


def test_the_agents_speak_for_the_files_brand(custom_store):
    assert shopping_agent_config().brand_name == "Juniper Coffee Roasters"
    assert merchant_agent_config().brand_name == "Juniper Coffee Roasters"


def test_the_web_apps_are_told_the_files_brand(custom_store):
    assert TestClient(custom_store).get("/capabilities").json()["brand_name"] == (
        "Juniper Coffee Roasters"
    )


def test_the_agents_speak_for_acme_without_a_store_file(monkeypatch):
    monkeypatch.delenv("ICOMMERCE_STORE_FILE", raising=False)

    assert shopping_agent_config().brand_name == "ACME Supply"


def test_a_shopper_can_buy_from_the_custom_store(custom_store):
    """Demo mode signs every visitor in as one seeded shopper; a custom store has to
    have that shopper or nobody can open a session."""
    client = TestClient(custom_store)
    session = client.post("/shopping/session")
    assert session.status_code == 200, session.text
    headers = {"X-Session-Id": session.json()["session_id"]}

    added = client.post(
        "/shopping/cart/add", headers=headers, json={"product_id": "ESPRESSO-250G", "quantity": 2}
    )
    assert added.status_code == 200
    ordered = client.post("/shopping/checkout", headers=headers)
    assert ordered.status_code == 200, ordered.text

    sold_out = client.post(
        "/shopping/cart/add", headers=headers, json={"product_id": "DRIPPER-WHT", "quantity": 1}
    )
    assert sold_out.status_code == 200
    assert client.post("/shopping/checkout", headers=headers).status_code == 409


def test_the_demo_shopper_is_created_alongside_the_files_customers(custom_store):
    commerce = custom_store.state.context.store.commerce
    emails = {customer.email for customer in commerce.customers.list()}

    assert {DEMO_SHOPPER_EMAIL, "sam@example.invalid"} <= emails


def test_a_bad_store_file_stops_the_host_before_it_opens_a_store(tmp_path, monkeypatch):
    monkeypatch.setenv("ICOMMERCE_STORE_FILE", str(_write(tmp_path, {"products": []})))

    with pytest.raises(StoreFileError):
        create_app(str(tmp_path / "never.db"))

    assert not (tmp_path / "never.db").exists()


def test_the_mcp_servers_describe_the_files_brand(custom_store):
    from mcp_servers import merchant, shopping

    for module in (shopping, merchant):
        instructions = module.server_instructions()
        assert "Juniper Coffee Roasters" in instructions
        assert "ACME" not in instructions


def test_the_mcp_servers_describe_acme_without_a_store_file(monkeypatch):
    from mcp_servers import merchant, shopping

    monkeypatch.delenv("ICOMMERCE_STORE_FILE", raising=False)
    assert "ACME Supply storefront tools" in shopping.server_instructions()
    assert "ACME Supply merchant back-office tools" in merchant.server_instructions()


def test_a_demo_order_from_the_custom_store_does_not_carry_acmes_address(custom_store):
    client = TestClient(custom_store)
    headers = {"X-Session-Id": client.post("/shopping/session").json()["session_id"]}
    client.post(
        "/shopping/cart/add", headers=headers, json={"product_id": "ESPRESSO-250G", "quantity": 1}
    )
    assert client.post("/shopping/checkout", headers=headers).status_code == 200

    rows = (
        custom_store.state.context.store.readonly_sql()
        .execute("SELECT shipping_address FROM orders")
        .fetchall()
    )
    assert rows
    assert all("ACME" not in str(row[0]) for row in rows)
    assert any("Juniper Coffee Roasters" in str(row[0]) for row in rows)
