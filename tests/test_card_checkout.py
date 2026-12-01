"""Card checkout through a hosted payment page (Stripe Checkout).

The shopper is sent to the provider's page; the order is placed only when the provider's
signed webhook says the money moved, and only through the same guarded commit every
other checkout uses. Money that cannot become an order is parked for the operator to
refund -- never an oversell, never an order nobody paid for.
"""

import asyncio
import hashlib
import hmac
import json
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi.testclient import TestClient

from engine_backend.cards import (
    CardConfig,
    CardProviderError,
    CardProviderRefused,
    CheckoutSession,
    StripeCheckoutProvider,
    verify_stripe_signature,
)
from engine_backend.store import EngineStore
from host.app import create_app

WEBHOOK_SECRET = "whsec_test_secret_for_card_checkout"
ADDRESS = {
    "first_name": "Avery",
    "last_name": "Shopper",
    "line1": "100 Market Street",
    "city": "San Francisco",
    "state": "CA",
    "postal_code": "94105",
    "country": "US",
}
SKU = "TENT-RIDGE-TAN"  # seeded with 4


class FakeCardProvider:
    def __init__(self) -> None:
        self.sessions: list[dict] = []
        self.refunds: list[dict] = []
        self.fail_refund: Exception | None = None

    async def create_checkout(self, **request) -> CheckoutSession:
        self.sessions.append(request)
        number = len(self.sessions)
        return CheckoutSession(
            id=f"cs_test_{number}", url=f"https://checkout.stripe.test/c/pay/cs_test_{number}"
        )

    async def refund(self, **request) -> str:
        if self.fail_refund is not None:
            raise self.fail_refund
        self.refunds.append(request)
        return f"re_test_{len(self.refunds)}"

    async def aclose(self) -> None:
        return None


def _config(**overrides) -> CardConfig:
    values = {
        "enabled": True,
        "secret_key": "sk_test_card_checkout",
        "webhook_secret": WEBHOOK_SECRET,
        "success_url": "http://localhost:3000/?paid={PAYMENT_ID}",
        "cancel_url": "http://localhost:3000/",
    }
    return CardConfig(**{**values, **overrides})


def _client(engine_db, provider: FakeCardProvider | None = None, **config) -> TestClient:
    client = TestClient(
        create_app(
            engine_db("store.db"),
            card_config=_config(**config),
            card_provider=provider or FakeCardProvider(),
        )
    )
    client.seeded_orders = _order_rows(client)  # the demo store starts with some
    return client


def _shopper(client: TestClient) -> dict[str, str]:
    return {"X-Session-Id": client.post("/shopping/session").json()["session_id"]}


def _add(client, headers, quantity=1, sku=SKU):
    response = client.post(
        "/shopping/cart/add", headers=headers, json={"product_id": sku, "quantity": quantity}
    )
    assert response.status_code == 200
    return response.json()


def _start(client, headers):
    return client.post(
        "/shopping/checkout/card", headers=headers, json={"shipping_address": ADDRESS}
    )


def _signed(payload: dict, *, secret: str = WEBHOOK_SECRET, at: int | None = None):
    body = json.dumps(payload).encode()
    timestamp = int(time.time()) if at is None else at
    signature = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256)
    return body, {"Stripe-Signature": f"t={timestamp},v1={signature.hexdigest()}"}


def _paid_event(payment: dict, provider: FakeCardProvider, **overrides) -> dict:
    request = next(s for s in provider.sessions if s["payment_id"] == payment["payment_id"])
    session = {
        "id": payment["provider_session_id"],
        "object": "checkout.session",
        "payment_status": "paid",
        "amount_total": request["amount_minor"],
        "currency": request["currency"],
        "payment_intent": "pi_test_1",
        "metadata": {"payment_id": payment["payment_id"]},
        **overrides,
    }
    return {
        "id": "evt_test_1",
        "type": "checkout.session.completed",
        "data": {"object": session},
    }


def _deliver(client, event: dict, **signing):
    body, headers = _signed(event, **signing)
    return client.post("/webhooks/stripe", content=body, headers=headers)


def _order_rows(client) -> int:
    return (
        client.app.state.context.store.readonly_sql()
        .execute("SELECT count(*) FROM orders")
        .fetchone()[0]
    )


def _orders(client) -> int:
    """Orders placed since the client was created."""
    return _order_rows(client) - client.seeded_orders


def _status(client, headers, payment_id) -> dict:
    response = client.get(f"/shopping/checkout/card/{payment_id}", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def _started(engine_db, quantity=1):
    provider = FakeCardProvider()
    client = _client(engine_db, provider)
    headers = _shopper(client)
    cart = _add(client, headers, quantity)
    started = _start(client, headers)
    assert started.status_code == 200, started.text
    return client, provider, headers, cart, started.json()


# -- Off by default ---------------------------------------------------------------


def test_card_checkout_is_off_unless_configured(engine_db):
    client = TestClient(create_app(engine_db("store.db")))
    headers = _shopper(client)
    _add(client, headers)

    assert client.get("/capabilities").json()["card_checkout"] == "disabled"
    assert _start(client, headers).status_code == 404
    assert client.post("/webhooks/stripe", content=b"{}").status_code == 404


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"secret_key": ""}, "STRIPE_SECRET_KEY"),
        ({"secret_key": "pk_test_publishable"}, "STRIPE_SECRET_KEY"),
        ({"webhook_secret": ""}, "STRIPE_WEBHOOK_SECRET"),
        ({"webhook_secret": "not-a-signing-secret"}, "STRIPE_WEBHOOK_SECRET"),
        ({"success_url": "javascript:alert(1)"}, "ICOMMERCE_CARD_SUCCESS_URL"),
        ({"cancel_url": ""}, "ICOMMERCE_CARD_CANCEL_URL"),
    ],
)
def test_an_enabled_rail_with_bad_settings_refuses_to_start(overrides, reason):
    with pytest.raises(ValueError, match=reason):
        _config(**overrides).validate()


def test_a_disabled_rail_needs_no_settings():
    CardConfig(enabled=False).validate()


# -- Starting a payment -----------------------------------------------------------


def test_starting_sends_the_shopper_to_the_providers_page_for_the_cart_total(engine_db):
    client, provider, headers, cart, payment = _started(engine_db, quantity=2)

    assert client.get("/capabilities").json()["card_checkout"] == "available"
    assert payment["state"] == "pending"
    assert payment["checkout_url"] == "https://checkout.stripe.test/c/pay/cs_test_1"
    assert payment["amount"] == cart["grand_total_exact"]
    request = provider.sessions[0]
    assert request["amount_minor"] == int(Decimal(cart["grand_total_exact"]) * 100)
    assert request["currency"] == cart["currency"].lower()
    assert request["payment_id"] == payment["payment_id"]
    assert request["success_url"] == f"http://localhost:3000/?paid={payment['payment_id']}"
    assert _orders(client) == 0, "nothing is ordered until the provider says it was paid"


def test_starting_twice_for_the_same_cart_reuses_the_payment(engine_db):
    client, provider, headers, _, first = _started(engine_db)

    second = _start(client, headers).json()

    assert second["payment_id"] == first["payment_id"]
    assert len(provider.sessions) == 1


def test_a_changed_cart_gets_a_new_payment(engine_db):
    client, provider, headers, _, first = _started(engine_db)
    _add(client, headers)

    second = _start(client, headers).json()

    assert second["payment_id"] != first["payment_id"]
    assert _status(client, headers, first["payment_id"])["state"] == "expired"
    assert provider.sessions[1]["amount_minor"] > provider.sessions[0]["amount_minor"]


def test_nobody_is_sent_to_pay_for_stock_the_store_does_not_hold(engine_db):
    provider = FakeCardProvider()
    client = _client(engine_db, provider)
    headers = _shopper(client)
    _add(client, headers, 6)

    refused = _start(client, headers)

    assert refused.status_code == 409
    assert refused.json()["detail"]["error_code"] == "cart.insufficient_stock"
    assert provider.sessions == []


def test_an_empty_cart_cannot_start_a_payment(engine_db):
    client = _client(engine_db)
    assert _start(client, _shopper(client)).status_code == 409


def test_a_provider_failure_leaves_no_live_payment(engine_db):
    class Down(FakeCardProvider):
        async def create_checkout(self, **request):
            raise CardProviderError("provider refused the request")

    client = _client(engine_db, Down())
    headers = _shopper(client)
    _add(client, headers)

    assert _start(client, headers).status_code == 502
    payments = client.get("/merchant/card-payments", headers=_operator(client)).json()
    assert payments["payments"] == []


def test_a_payment_is_only_visible_to_its_own_session(engine_db):
    client, _, _, _, payment = _started(engine_db)
    other = _shopper(client)
    response = client.get(f"/shopping/checkout/card/{payment['payment_id']}", headers=other)
    assert response.status_code == 404


# -- The webhook ------------------------------------------------------------------


def _row(client, payment_id) -> dict:
    return client.app.state.context.card_payments.ledger.get(payment_id)


def _operator(client) -> dict[str, str]:
    return {"X-Session-Id": client.post("/merchant/session").json()["session_id"]}


def test_a_paid_webhook_places_the_order(engine_db):
    client, provider, headers, cart, payment = _started(engine_db, quantity=2)

    delivered = _deliver(client, _paid_event(_row(client, payment["payment_id"]), provider))

    assert delivered.status_code == 200
    status = _status(client, headers, payment["payment_id"])
    assert status["state"] == "completed"
    assert status["order_number"]
    assert _orders(client) == 1
    stock = client.app.state.context.store.commerce.inventory.get_stock(SKU)
    assert int(stock.total_allocated) == 2, "the order's units, counted once"


def test_the_same_webhook_delivered_twice_places_one_order(engine_db):
    client, provider, headers, _, payment = _started(engine_db)
    event = _paid_event(_row(client, payment["payment_id"]), provider)

    assert _deliver(client, event).status_code == 200
    assert _deliver(client, event).status_code == 200

    assert _orders(client) == 1
    assert _status(client, headers, payment["payment_id"])["state"] == "completed"


@pytest.mark.parametrize(
    "signing",
    [{"secret": "whsec_someone_elses_secret"}, {"at": int(time.time()) - 3600}],
    ids=["wrong secret", "stale timestamp"],
)
def test_a_webhook_that_does_not_verify_is_refused(engine_db, signing):
    client, provider, headers, _, payment = _started(engine_db)

    refused = _deliver(
        client, _paid_event(_row(client, payment["payment_id"]), provider), **signing
    )

    assert refused.status_code == 400
    assert _orders(client) == 0
    assert _status(client, headers, payment["payment_id"])["state"] == "pending"


def test_a_webhook_with_no_signature_is_refused(engine_db):
    client, provider, _, _, payment = _started(engine_db)
    body = json.dumps(_paid_event(_row(client, payment["payment_id"]), provider)).encode()

    assert client.post("/webhooks/stripe", content=body).status_code == 400
    assert _orders(client) == 0


def test_an_unpaid_or_unrelated_event_is_acknowledged_and_ignored(engine_db):
    client, provider, headers, _, payment = _started(engine_db)
    row = _row(client, payment["payment_id"])

    unpaid = _deliver(client, _paid_event(row, provider, payment_status="unpaid"))
    unrelated = _deliver(client, {"id": "evt_x", "type": "customer.created", "data": {}})
    unknown = _deliver(client, _paid_event({**row, "payment_id": "card_missing"}, _Echo(provider)))

    assert (unpaid.status_code, unrelated.status_code, unknown.status_code) == (200, 200, 200)
    assert _orders(client) == 0
    assert _status(client, headers, payment["payment_id"])["state"] == "pending"


class _Echo:
    """Lets `_paid_event` build an event for a payment id the ledger does not hold."""

    def __init__(self, provider: FakeCardProvider) -> None:
        self.sessions = [{**provider.sessions[0], "payment_id": "card_missing"}]


def test_an_expired_session_closes_the_payment(engine_db):
    client, provider, headers, _, payment = _started(engine_db)
    event = _paid_event(_row(client, payment["payment_id"]), provider, payment_status="unpaid")
    event["type"] = "checkout.session.expired"

    assert _deliver(client, event).status_code == 200
    assert _status(client, headers, payment["payment_id"])["state"] == "expired"


# -- Money that cannot become an order ----------------------------------------------


def test_a_payment_for_the_wrong_amount_is_parked_not_ordered(engine_db):
    client, provider, headers, _, payment = _started(engine_db)
    event = _paid_event(_row(client, payment["payment_id"]), provider, amount_total=100)

    assert _deliver(client, event).status_code == 200

    status = _status(client, headers, payment["payment_id"])
    assert status["state"] == "paid_unfulfilled"
    assert _orders(client) == 0


def test_a_cart_changed_after_starting_is_not_ordered_on_the_old_payment(engine_db):
    client, provider, headers, _, payment = _started(engine_db)
    _add(client, headers)

    _deliver(client, _paid_event(_row(client, payment["payment_id"]), provider))

    assert _status(client, headers, payment["payment_id"])["state"] == "paid_unfulfilled"
    assert _orders(client) == 0


def _paid_after_the_stock_went(engine_db):
    """The shopper pays so late that the cart's hold has lapsed and someone else has
    bought everything."""
    client, provider, headers, _, payment = _started(engine_db)
    context = client.app.state.context
    cart_id = context.storefront.session_cart_id(headers["X-Session-Id"])
    asyncio.run(context.storefront.release_cart_holds(cart_id))
    other = _shopper(client)
    _add(client, other, 4)
    assert client.post("/shopping/checkout", headers=other).status_code == 200
    delivered = _deliver(client, _paid_event(_row(client, payment["payment_id"]), provider))
    assert delivered.status_code == 200
    return client, provider, headers, payment


def test_a_payment_whose_stock_was_taken_is_parked_not_oversold(engine_db):
    client, _, headers, payment = _paid_after_the_stock_went(engine_db)

    assert _status(client, headers, payment["payment_id"])["state"] == "paid_unfulfilled"
    assert _orders(client) == 1, "only the other shopper's order"
    stock = client.app.state.context.store.commerce.inventory.get_stock(SKU)
    assert int(stock.total_available) == 0


def test_the_operator_refunds_a_parked_payment(engine_db):
    client, provider, headers, payment = _paid_after_the_stock_went(engine_db)
    operator = _operator(client)

    queue = client.get("/merchant/card-payments", headers=operator).json()["payments"]
    assert [(p["payment_id"], p["state"], p["refundable"]) for p in queue] == [
        (payment["payment_id"], "paid_unfulfilled", True)
    ]
    refunded = client.post(
        f"/merchant/card-payments/{payment['payment_id']}/refund", headers=operator
    )

    assert refunded.status_code == 200, refunded.text
    assert refunded.json()["state"] == "refunded"
    assert provider.refunds == [
        {
            "payment_intent": "pi_test_1",
            "amount_minor": provider.sessions[0]["amount_minor"],
            "idempotency_key": f"refund-{payment['payment_id']}",
        }
    ]
    again = client.post(f"/merchant/card-payments/{payment['payment_id']}/refund", headers=operator)
    assert again.status_code == 409
    assert len(provider.refunds) == 1


def test_a_refund_the_provider_refuses_leaves_the_payment_refundable(engine_db):
    client, provider, headers, payment = _paid_after_the_stock_went(engine_db)
    provider.fail_refund = CardProviderRefused("card declined the refund", code="declined")

    refused = client.post(
        f"/merchant/card-payments/{payment['payment_id']}/refund", headers=_operator(client)
    )

    assert refused.status_code == 502
    assert _status(client, headers, payment["payment_id"])["state"] == "paid_unfulfilled"


def test_a_completed_payment_is_not_refunded_from_this_queue(engine_db):
    client, provider, _, _, payment = _started(engine_db)
    _deliver(client, _paid_event(_row(client, payment["payment_id"]), provider))

    refused = client.post(
        f"/merchant/card-payments/{payment['payment_id']}/refund", headers=_operator(client)
    )

    assert refused.status_code == 409
    assert provider.refunds == []


def test_the_operator_can_retry_a_parked_payment_once_stock_is_back(engine_db):
    client, _, headers, payment = _paid_after_the_stock_went(engine_db)
    commerce = client.app.state.context.store.commerce
    commerce.inventory.adjust(SKU, 5, "restock")

    retried = client.post(
        f"/merchant/card-payments/{payment['payment_id']}/retry", headers=_operator(client)
    )

    assert retried.status_code == 200, retried.text
    assert retried.json()["state"] == "completed"
    assert _orders(client) == 2
    assert _status(client, headers, payment["payment_id"])["order_number"]


# -- The provider and the signature -------------------------------------------------


def test_the_stripe_signature_check():
    body = b'{"id":"evt_1"}'
    now = 1_800_000_000
    good = hmac.new(b"whsec_abc", f"{now}.".encode() + body, hashlib.sha256).hexdigest()

    verify_stripe_signature(body, f"t={now},v1={good}", "whsec_abc", now=now + 10)
    verify_stripe_signature(body, f"t={now},v1={'0' * 64},v1={good}", "whsec_abc", now=now)
    for header, at in [
        (f"t={now},v1={good}", now + 301),
        (f"t={now},v1={'0' * 64}", now),
        (f"t={now}", now),
        ("", now),
        (f"t=notanumber,v1={good}", now),
    ]:
        with pytest.raises(ValueError):
            verify_stripe_signature(body, header, "whsec_abc", now=at)
    with pytest.raises(ValueError):
        verify_stripe_signature(body + b" ", f"t={now},v1={good}", "whsec_abc", now=now)


async def test_the_stripe_provider_creates_a_checkout_session_and_a_refund():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/v1/checkout/sessions":
            return httpx.Response(200, json={"id": "cs_live_1", "url": "https://pay/cs_live_1"})
        return httpx.Response(200, json={"id": "re_1", "status": "succeeded"})

    provider = StripeCheckoutProvider(
        _config(), http=httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    session = await provider.create_checkout(
        payment_id="card_1",
        amount_minor=21900,
        currency="usd",
        description="Order from ACME Supply",
        customer_email="rowan@example.invalid",
        success_url="http://localhost:3000/?paid=card_1",
        cancel_url="http://localhost:3000/",
        expires_at=1_800_000_000,
    )
    refund_id = await provider.refund(
        payment_intent="pi_1", amount_minor=21900, idempotency_key="refund-card_1"
    )
    await provider.aclose()

    assert (session.id, session.url, refund_id) == ("cs_live_1", "https://pay/cs_live_1", "re_1")
    create, refund = seen
    assert create.headers["Authorization"] == "Bearer sk_test_card_checkout"
    assert create.headers["Idempotency-Key"] == "checkout-card_1"
    form = {key: value[0] for key, value in parse_qs(create.content.decode()).items()}
    assert form["mode"] == "payment"
    assert form["line_items[0][price_data][unit_amount]"] == "21900"
    assert form["line_items[0][price_data][currency]"] == "usd"
    assert form["line_items[0][quantity]"] == "1"
    assert form["metadata[payment_id]"] == "card_1"
    assert form["client_reference_id"] == "card_1"
    assert form["expires_at"] == "1800000000"
    assert refund.headers["Idempotency-Key"] == "refund-card_1"
    refund_form = {key: value[0] for key, value in parse_qs(refund.content.decode()).items()}
    assert refund_form == {"payment_intent": "pi_1", "amount": "21900"}


async def test_the_stripe_provider_reports_a_refusal():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": {"message": "Invalid API Key provided"}})

    provider = StripeCheckoutProvider(
        _config(), http=httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    with pytest.raises(CardProviderError, match="Invalid API Key"):
        await provider.refund(payment_intent="pi_1", amount_minor=1, idempotency_key="k")
    await provider.aclose()


# -- Stored data ------------------------------------------------------------------


def test_the_control_schema_upgrades_version_two_with_the_card_ledger(tmp_path):
    db_path = str(tmp_path / "version-two.db")
    EngineStore(db_path)
    connection = sqlite3.connect(db_path)
    connection.execute("DROP TABLE icommerce_card_payments")
    connection.execute("DROP TABLE icommerce_card_payment_events")
    connection.execute("DROP TABLE icommerce_autopilot_decisions")
    connection.execute("DROP TABLE icommerce_autopilot_state")
    connection.execute("DELETE FROM icommerce_agent_schema_migrations WHERE version >= 3")
    connection.commit()
    connection.close()

    EngineStore(db_path)

    connection = sqlite3.connect(db_path)
    version = connection.execute(
        "SELECT MAX(version) FROM icommerce_agent_schema_migrations"
    ).fetchone()[0]
    tables = {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE name LIKE 'icommerce_card_%' AND type = 'table'"
        )
    }
    connection.close()
    assert version == 4
    assert tables == {"icommerce_card_payments", "icommerce_card_payment_events"}


async def test_the_stripe_provider_can_be_pointed_at_a_local_stand_in():
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json={"id": "re_1"})

    provider = StripeCheckoutProvider(
        _config(api_base="http://127.0.0.1:12111"),
        http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    await provider.refund(payment_intent="pi_1", amount_minor=1, idempotency_key="k")
    await provider.aclose()

    assert seen == ["http://127.0.0.1:12111/v1/refunds"]


@pytest.mark.parametrize("api_base", ["http://stripe.example.com", "ftp://127.0.0.1", ""])
def test_the_provider_address_must_be_https_unless_it_is_this_machine(api_base):
    with pytest.raises(ValueError, match="STRIPE_API_BASE"):
        _config(api_base=api_base).validate()


def test_two_deliveries_racing_to_record_the_same_payment_are_both_acknowledged(engine_db):
    client, provider, headers, _, payment = _started(engine_db)
    payments = client.app.state.context.card_payments
    record_paid = payments.record_paid

    async def lose_the_race(session):
        # another worker records and completes it between this delivery's read and write
        client.app.state.context.card_payments.record_paid = record_paid
        assert _deliver(client, event).status_code == 200
        return await record_paid(session)

    event = _paid_event(_row(client, payment["payment_id"]), provider)
    payments.record_paid = lose_the_race

    assert _deliver(client, event).status_code == 200
    assert _orders(client) == 1
    assert _status(client, headers, payment["payment_id"])["state"] == "completed"


def test_card_payment_outcomes_are_counted(engine_db):
    client, provider, _, _, payment = _started(engine_db)
    _deliver(client, _paid_event(_row(client, payment["payment_id"]), provider))

    rendered = client.app.state.context.metrics.render()

    assert 'icommerce_card_payments_total{action="start",outcome="pending"} 1' in rendered
    assert 'icommerce_card_payments_total{action="webhook",outcome="completed"} 1' in rendered


# -- A commit the host did not live to finish ------------------------------------------


def _age(client, payment_id: str, seconds: int) -> None:
    """Make the payment's last change look ``seconds`` old."""
    stamp = (datetime.now(UTC) - timedelta(seconds=seconds)).isoformat()
    asyncio.run(
        client.app.state.context.store.write_sql(
            "UPDATE icommerce_card_payments SET updated_at = ? WHERE payment_id = ?",
            (stamp, payment_id),
        )
    )


def _stranded_after_the_order(engine_db):
    """The order is placed, then the host dies before the payment is marked completed."""
    client, provider, headers, _, payment = _started(engine_db)
    payments = client.app.state.context.card_payments
    real = payments.transition

    async def dies_before_completing(payment_id, expected, state, **fields):
        if state == "completed":
            raise RuntimeError("host died")
        return await real(payment_id, expected, state, **fields)

    payments.transition = dies_before_completing
    with pytest.raises(RuntimeError, match="host died"):
        _deliver(client, _paid_event(_row(client, payment["payment_id"]), provider))
    payments.transition = real
    assert _status(client, headers, payment["payment_id"])["state"] == "committing"
    assert _orders(client) == 1
    return client, headers, payment


def test_a_commit_that_placed_its_order_is_finished_when_the_operator_looks(engine_db):
    client, headers, payment = _stranded_after_the_order(engine_db)
    _age(client, payment["payment_id"], 600)

    listed = client.get("/merchant/card-payments", headers=_operator(client))

    assert listed.status_code == 200, listed.text
    status = _status(client, headers, payment["payment_id"])
    assert status["state"] == "completed"
    assert status["order_number"]
    assert _orders(client) == 1, "the order is found, not placed again"


def test_a_commit_that_never_placed_an_order_is_parked_for_the_operator(engine_db):
    client, _, headers, _, payment = _started(engine_db)
    ledger = client.app.state.context.card_payments.ledger
    ledger.transition(payment["payment_id"], {"pending"}, "paid")
    ledger.transition(payment["payment_id"], {"paid"}, "committing")
    _age(client, payment["payment_id"], 600)

    client.get("/merchant/card-payments", headers=_operator(client))

    assert _status(client, headers, payment["payment_id"])["state"] == "paid_unfulfilled"
    assert _orders(client) == 0
    retried = client.post(
        f"/merchant/card-payments/{payment['payment_id']}/retry", headers=_operator(client)
    )
    assert retried.json()["state"] == "completed"
    assert _orders(client) == 1


def test_a_commit_still_in_progress_is_left_alone(engine_db):
    client, headers, payment = _stranded_after_the_order(engine_db)

    client.get("/merchant/card-payments", headers=_operator(client))

    assert _status(client, headers, payment["payment_id"])["state"] == "committing"


# -- Found in review: states with no way out, and money credited to the wrong order ----


def _busy(client):
    """Make the next commit find the host too busy, as a contended stock lock does."""
    from fastapi import HTTPException

    context = client.app.state.context
    real = context.commit_cart

    async def busy(**_):
        raise HTTPException(status_code=503, detail="inventory commit is busy")

    context.commit_cart = busy
    return lambda: setattr(context, "commit_cart", real)


def test_a_retry_that_finds_the_host_busy_leaves_the_payment_parked(engine_db):
    client, _, headers, payment = _paid_after_the_stock_went(engine_db)
    client.app.state.context.store.commerce.inventory.adjust(SKU, 5, "restock")
    restore = _busy(client)

    busy = client.post(
        f"/merchant/card-payments/{payment['payment_id']}/retry", headers=_operator(client)
    )
    restore()

    assert busy.status_code == 503
    assert _status(client, headers, payment["payment_id"])["state"] == "paid_unfulfilled"
    again = client.post(
        f"/merchant/card-payments/{payment['payment_id']}/retry", headers=_operator(client)
    )
    assert again.json()["state"] == "completed"


def test_a_paid_payment_nobody_came_back_for_is_parked_when_the_operator_looks(engine_db):
    """The webhook found the host busy and the provider stopped retrying."""
    client, provider, headers, _, payment = _started(engine_db)
    restore = _busy(client)
    assert (
        _deliver(client, _paid_event(_row(client, payment["payment_id"]), provider)).status_code
        == 503
    )
    restore()
    assert _status(client, headers, payment["payment_id"])["state"] == "paid"
    _age(client, payment["payment_id"], 7200)

    client.get("/merchant/card-payments", headers=_operator(client))

    assert _status(client, headers, payment["payment_id"])["state"] == "paid_unfulfilled"


def test_nobody_is_sent_to_pay_for_a_product_taken_off_sale(engine_db):
    from engine_backend.catalog import set_paused

    client = _client(engine_db, FakeCardProvider())
    headers = _shopper(client)
    _add(client, headers)
    store = client.app.state.context.store
    product_id = store.commerce.products.get_variant_by_sku(SKU).product_id
    asyncio.run(set_paused(store, product_id, True))

    refused = _start(client, headers)

    assert refused.status_code == 409
    assert refused.json()["detail"]["error_code"] == "cart.unavailable_product"


def test_a_refund_interrupted_midway_can_be_finished(engine_db):
    client, provider, headers, payment = _paid_after_the_stock_went(engine_db)
    provider.fail_refund = RuntimeError("connection dropped; the provider may have refunded")
    with pytest.raises(RuntimeError):
        client.post(
            f"/merchant/card-payments/{payment['payment_id']}/refund", headers=_operator(client)
        )
    provider.fail_refund = None
    assert _status(client, headers, payment["payment_id"])["state"] == "refunding"
    retry = client.post(
        f"/merchant/card-payments/{payment['payment_id']}/retry", headers=_operator(client)
    )
    assert retry.status_code == 409, "money that may be on its way back is never ordered"
    _age(client, payment["payment_id"], 600)

    listed = client.get("/merchant/card-payments", headers=_operator(client)).json()["payments"]
    row = next(p for p in listed if p["payment_id"] == payment["payment_id"])
    assert row["refundable"] is True and row["retryable"] is False
    finished = client.post(
        f"/merchant/card-payments/{payment['payment_id']}/refund", headers=_operator(client)
    )

    assert finished.status_code == 200, finished.text
    assert finished.json()["state"] == "refunded"
    assert provider.refunds[0]["idempotency_key"] == f"refund-{payment['payment_id']}"


def test_a_payment_for_the_wrong_amount_can_be_refunded_but_never_ordered(engine_db):
    client, provider, headers, _, payment = _started(engine_db)
    event = _paid_event(_row(client, payment["payment_id"]), provider, amount_total=100)
    assert _deliver(client, event).status_code == 200
    assert _status(client, headers, payment["payment_id"])["state"] == "paid_unfulfilled"

    retried = client.post(
        f"/merchant/card-payments/{payment['payment_id']}/retry", headers=_operator(client)
    )
    refunded = client.post(
        f"/merchant/card-payments/{payment['payment_id']}/refund", headers=_operator(client)
    )

    assert retried.status_code == 409
    assert _orders(client) == 0
    assert refunded.status_code == 200
    assert provider.refunds[0]["amount_minor"] is None, "whatever was actually paid goes back"


def test_a_payment_for_a_cart_that_was_already_ordered_is_parked(engine_db):
    """The shopper started a card payment, checked out another way, then paid anyway."""
    client, provider, headers, _, payment = _started(engine_db)
    assert client.post("/shopping/checkout", headers=headers).status_code == 200
    assert _orders(client) == 1

    assert (
        _deliver(client, _paid_event(_row(client, payment["payment_id"]), provider)).status_code
        == 200
    )

    status = _status(client, headers, payment["payment_id"])
    assert status["state"] == "paid_unfulfilled", "refundable, not credited to that order"
    assert _orders(client) == 1


def test_a_cart_with_card_money_against_it_cannot_be_checked_out_another_way(engine_db):
    client, _, headers, payment = _paid_after_the_stock_went(engine_db)
    client.app.state.context.store.commerce.inventory.adjust(SKU, 5, "restock")

    refused = client.post("/shopping/checkout", headers=headers)

    assert refused.status_code == 409
    assert refused.json()["detail"]["error_code"] == "cart.payment_in_progress"
    assert _orders(client) == 1, "only the other shopper's order"


def test_a_cart_that_was_already_ordered_cannot_start_a_card_payment(engine_db):
    client = _client(engine_db, FakeCardProvider())
    headers = _shopper(client)
    _add(client, headers)
    assert client.post("/shopping/checkout", headers=headers).status_code == 200

    assert _start(client, headers).status_code == 409


def test_one_payment_that_cannot_be_recovered_does_not_hide_the_queue(engine_db):
    client, headers, payment = _stranded_after_the_order(engine_db)
    _age(client, payment["payment_id"], 600)
    context = client.app.state.context

    async def broken(*_, **__):
        raise RuntimeError("kernel unavailable")

    real = context.kernel.execute
    context.kernel.execute = broken
    listed = client.get("/merchant/card-payments", headers=_operator(client))
    context.kernel.execute = real

    assert listed.status_code == 200
    assert _status(client, headers, payment["payment_id"])["state"] == "committing"


def test_a_parked_payment_does_not_show_the_operator_a_session_id(engine_db):
    client, provider, headers, _, payment = _started(engine_db)
    context = client.app.state.context

    async def gone(**_):
        raise KeyError(headers["X-Session-Id"])

    context.commit_cart = gone
    assert (
        _deliver(client, _paid_event(_row(client, payment["payment_id"]), provider)).status_code
        == 200
    )

    listed = client.get("/merchant/card-payments", headers=_operator(client)).json()["payments"]
    row = next(p for p in listed if p["payment_id"] == payment["payment_id"])
    assert headers["X-Session-Id"] not in (row["last_error"] or "")


# -- Found in the second review -------------------------------------------------------


def _refund(client, payment):
    return client.post(
        f"/merchant/card-payments/{payment['payment_id']}/refund", headers=_operator(client)
    )


def _retry(client, payment):
    return client.post(
        f"/merchant/card-payments/{payment['payment_id']}/retry", headers=_operator(client)
    )


def test_once_a_refund_has_been_asked_for_the_payment_is_never_ordered(engine_db):
    """Even a refusal: the operator decided this money goes back."""
    from engine_backend.cards import CardProviderRefused

    client, provider, headers, payment = _paid_after_the_stock_went(engine_db)
    client.app.state.context.store.commerce.inventory.adjust(SKU, 5, "restock")
    provider.fail_refund = CardProviderRefused("insufficient balance", code="balance_insufficient")
    assert _refund(client, payment).status_code == 502
    provider.fail_refund = None

    assert _status(client, headers, payment["payment_id"])["state"] == "paid_unfulfilled"
    assert _retry(client, payment).status_code == 409
    assert _refund(client, payment).json()["state"] == "refunded"


def test_a_provider_error_that_does_not_say_what_happened_keeps_the_refund_open(engine_db):
    """A 5xx or a proxy's error page can follow a refund that was made."""
    client, provider, headers, payment = _paid_after_the_stock_went(engine_db)
    provider.fail_refund = CardProviderError("card provider returned HTTP 502 without JSON")

    assert _refund(client, payment).status_code == 502

    assert _status(client, headers, payment["payment_id"])["state"] == "refunding"
    assert _retry(client, payment).status_code == 409


def test_a_refund_the_provider_says_was_already_made_is_recorded_as_refunded(engine_db):
    from engine_backend.cards import CardProviderRefused

    client, provider, headers, payment = _paid_after_the_stock_went(engine_db)
    provider.fail_refund = CardProviderRefused(
        "Charge has already been refunded.", code="charge_already_refunded"
    )

    refunded = _refund(client, payment)

    assert refunded.status_code == 200, refunded.text
    assert _status(client, headers, payment["payment_id"])["state"] == "refunded"


def test_another_rail_is_refused_before_it_takes_money_for_a_cart_with_card_money(engine_db):
    from fastapi import HTTPException

    client, _, headers, payment = _paid_after_the_stock_went(engine_db)
    context = client.app.state.context
    cart_id = context.storefront.session_cart_id(headers["X-Session-Id"])

    with pytest.raises(HTTPException) as refused:
        asyncio.run(context.require_no_card_payment(cart_id))

    assert refused.value.status_code == 409
    assert refused.value.detail["error_code"] == "cart.payment_in_progress"
    asyncio.run(context.require_no_card_payment(cart_id, card_payment_id=payment["payment_id"]))
    import inspect

    from host.routes import stablecoin

    assert inspect.getsource(stablecoin).count("require_no_card_payment") >= 2


def test_a_payments_own_commit_is_not_blocked_by_a_second_payment_for_the_cart(engine_db):
    """A superseded payment page stays payable, so two can be in flight for one cart."""
    client, provider, headers, payment = _paid_after_the_stock_went(engine_db)
    context = client.app.state.context
    cart_id = context.storefront.session_cart_id(headers["X-Session-Id"])
    ledger = context.card_payments.ledger
    row = dict(_row(client, payment["payment_id"]))
    with sqlite3.connect(context.store.db_path) as connection:
        other = {**row, "payment_id": "card_other", "provider_session_id": "cs_other"}
        connection.execute(
            f"INSERT INTO icommerce_card_payments ({', '.join(other)}) "
            f"VALUES ({', '.join('?' for _ in other)})",
            tuple(other.values()),
        )
    assert set(ledger.in_flight_for_cart(cart_id)) == {payment["payment_id"], "card_other"}

    asyncio.run(context.require_no_card_payment(cart_id, card_payment_id=payment["payment_id"]))


def test_a_draft_made_before_a_new_stores_first_restart_stays_a_draft(tmp_path):
    from stateset_embedded import CreateProductVariantInput

    path = str(tmp_path / "new.db")
    store = EngineStore(path)
    draft = store.commerce.products.create(
        name="Unpublished thing",
        description="Not announced yet.",
        variants=[CreateProductVariantInput(sku="DRAFT-1", price=10.0, name="Default")],
    )
    del store

    assert EngineStore(path).commerce.products.get(draft.id).status == "draft"


# -- Found in the third review --------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "refused"),
    [
        (400, True),
        (402, True),
        (404, True),
        (401, False),
        (403, False),
        (429, False),
        (409, False),
        (500, False),
    ],
)
async def test_only_an_answer_about_the_request_itself_counts_as_a_refusal(status, refused):
    """A bad key or a rate limit says nothing about the refund, and must not mark the
    payment as one whose refund was refused."""
    from engine_backend.cards import CardProviderRefused

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"error": {"message": "no", "code": "some_code"}})

    provider = StripeCheckoutProvider(
        _config(), http=httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    with pytest.raises(CardProviderError) as raised:
        await provider.refund(payment_intent="pi_1", amount_minor=1, idempotency_key="k")
    await provider.aclose()

    assert isinstance(raised.value, CardProviderRefused) is refused


def test_a_refund_asked_for_again_after_a_refusal_is_a_new_request(engine_db):
    """The provider replays its stored answer for a key it has seen, refusals included,
    so repeating the key would repeat the refusal after its cause was put right. And
    what can still be refunded may be less than the whole: part may have gone back in
    the provider's own dashboard."""
    from engine_backend.cards import CardProviderRefused

    client, provider, _, payment = _paid_after_the_stock_went(engine_db)
    provider.fail_refund = CardProviderRefused(
        "amount exceeds what is left", code="amount_too_large"
    )
    assert _refund(client, payment).status_code == 502
    provider.fail_refund = None

    assert _refund(client, payment).json()["state"] == "refunded"

    again = provider.refunds[0]
    assert again["idempotency_key"] == f"refund-{payment['payment_id']}-2"
    assert again["amount_minor"] is None, "whatever is left goes back"


def test_the_operator_is_told_when_a_refunds_outcome_is_unknown(engine_db):
    client, provider, _, payment = _paid_after_the_stock_went(engine_db)
    provider.fail_refund = CardProviderError("card provider returned HTTP 502 without JSON")

    unknown = _refund(client, payment)

    assert unknown.status_code == 502
    assert "may have been made" in unknown.json()["detail"]
    assert "not made" not in unknown.json()["detail"]


def test_the_operator_is_told_why_a_refused_refund_cannot_be_ordered(engine_db):
    from engine_backend.cards import CardProviderRefused

    client, provider, _, payment = _paid_after_the_stock_went(engine_db)
    provider.fail_refund = CardProviderRefused("disputed", code="charge_disputed")
    _refund(client, payment)

    retried = _retry(client, payment)

    assert retried.status_code == 409
    assert "refund" in retried.json()["detail"] and "amount" not in retried.json()["detail"]
