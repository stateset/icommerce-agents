import asyncio
import base64
import json
import sqlite3
import time
from datetime import UTC, datetime, timedelta

import httpx
import jwt
import pytest
from fastapi.testclient import TestClient

from engine_backend.stablecoins import (
    FacilitatorResult,
    FacilitatorUncertain,
    HttpStablecoinRefundProvider,
    HttpX402Facilitator,
    RefundResult,
    RefundUncertain,
    StablecoinConfig,
)
from host.app import create_app
from host.auth import AuthConfig

PAYER = "0x1111111111111111111111111111111111111111"
PAY_TO = "0x2222222222222222222222222222222222222222"
USDC = "0x3333333333333333333333333333333333333333"
ADDRESS = {
    "first_name": "Avery",
    "last_name": "Shopper",
    "line1": "100 Market Street",
    "city": "San Francisco",
    "state": "CA",
    "postal_code": "94105",
    "country": "US",
}
AUTH_SECRET = "stablecoin-test-secret-long-enough-for-hs256"


class FakeFacilitator:
    def __init__(self, *, settle_uncertain: bool = False, payer: str = PAYER) -> None:
        self.settle_uncertain = settle_uncertain
        self.payer = payer
        self.verify_calls = 0
        self.settle_calls = 0

    async def verify(self, payment_payload, requirements):
        self.verify_calls += 1
        assert payment_payload["x402Version"] == 2
        assert requirements["amount"] == "219000000"
        return FacilitatorResult(success=True, payer=self.payer, network="eip155:8453")

    async def settle(self, payment_payload, requirements):
        self.settle_calls += 1
        if self.settle_uncertain:
            raise FacilitatorUncertain("settlement outcome is unknown")
        return FacilitatorResult(
            success=True,
            payer=self.payer,
            network="eip155:8453",
            transaction="0x" + "a" * 64,
        )


class FakeRefundProvider:
    def __init__(self, *, uncertain: bool = False, rejected: bool = False) -> None:
        self.uncertain = uncertain
        self.rejected = rejected
        self.calls: list[tuple[dict, str]] = []

    async def refund(self, request, idempotency_key):
        self.calls.append((request, idempotency_key))
        if self.uncertain:
            raise RefundUncertain("refund outcome is unknown")
        return RefundResult(
            success=not self.rejected,
            transaction=None if self.rejected else "0x" + "d" * 64,
            reason="treasury rejected" if self.rejected else None,
            network="eip155:8453",
        )


def _config(*, refunds: bool = False) -> StablecoinConfig:
    return StablecoinConfig(
        enabled=True,
        facilitator_url="https://facilitator.example",
        public_base_url="https://commerce.example",
        network="eip155:8453",
        asset_symbol="USDC",
        asset_address=USDC,
        asset_decimals=6,
        pay_to=PAY_TO,
        quote_ttl_seconds=300,
        refund_url="https://treasury.example/refunds" if refunds else "",
    )


def _signature(quote: dict) -> str:
    now = int(time.time())
    accepted = quote["accepts"][0]
    payload = {
        "x402Version": 2,
        "accepted": accepted,
        "payload": {
            "signature": "0x" + "a" * 130,
            "authorization": {
                "from": PAYER,
                "to": accepted["payTo"],
                "value": accepted["amount"],
                "validAfter": str(now - 5),
                "validBefore": str(now + 60),
                "nonce": "0x" + "c" * 64,
            },
        },
    }
    return base64.b64encode(json.dumps(payload).encode()).decode()


def _client(
    engine_db, facilitator: FakeFacilitator, refund_provider: FakeRefundProvider | None = None
) -> TestClient:
    return TestClient(
        create_app(
            engine_db("store.db"),
            stablecoin_config=_config(refunds=refund_provider is not None),
            stablecoin_facilitator=facilitator,
            stablecoin_refund_provider=refund_provider,
        )
    )


def _cart_and_quote(client: TestClient) -> tuple[dict[str, str], dict, str]:
    session_id = client.post("/shopping/session").json()["session_id"]
    headers = {"X-Session-Id": session_id}
    added = client.post(
        "/shopping/cart/add",
        headers=headers,
        json={"product_id": "TENT-RIDGE-GRN", "quantity": 1},
    )
    assert added.status_code == 200
    quote = client.post(
        "/shopping/checkout/stablecoin/quote",
        headers=headers,
        json={"shipping_address": ADDRESS, "payer_address": PAYER},
    )
    assert quote.status_code == 402
    return headers, quote.json(), quote.headers["PAYMENT-REQUIRED"]


def _complete_payment(client: TestClient) -> dict:
    headers, quote, _ = _cart_and_quote(client)
    response = client.post(
        f"/shopping/checkout/stablecoin/{quote['paymentId']}",
        headers={**headers, "PAYMENT-SIGNATURE": _signature(quote)},
        json={"quote_digest": quote["quoteDigest"]},
    )
    assert response.status_code == 200
    return response.json()


def test_capabilities_never_imply_stablecoin_refunds_are_implemented(engine_db):
    client = _client(engine_db, FakeFacilitator())

    capabilities = client.get("/capabilities").json()

    assert capabilities["stablecoin_checkout"] == "available"
    assert capabilities["stablecoin_refunds"] == "deployment_integration_required"


def test_stablecoin_refund_is_digest_bound_idempotent_and_balance_limited(engine_db):
    provider = FakeRefundProvider()
    client = _client(engine_db, FakeFacilitator(), provider)
    payment = _complete_payment(client)
    merchant = {"X-Session-Id": client.post("/merchant/session").json()["session_id"]}

    assert client.get("/capabilities").json()["stablecoin_refunds"] == "available"
    preview = client.post(
        "/merchant/stablecoin-refunds/preview",
        headers=merchant,
        json={"payment_id": payment["payment_id"], "amount": "19.00"},
    )
    assert preview.status_code == 200
    proposal = preview.json()
    request = {
        "payment_id": payment["payment_id"],
        "amount": "19.00",
        "proposal_digest": proposal["proposal_digest"],
        "idempotency_key": "stable-refund-1",
    }
    applied = client.post("/merchant/stablecoin-refunds", headers=merchant, json=request)
    retried = client.post("/merchant/stablecoin-refunds", headers=merchant, json=request)

    assert applied.status_code == retried.status_code == 200
    assert applied.json() == retried.json()
    assert applied.json()["state"] == "completed"
    assert applied.json()["transaction_hash"] == "0x" + "d" * 64
    assert provider.calls[0][0]["to"] == PAYER
    assert provider.calls[0][0]["amount"] == "19000000"
    assert len(provider.calls) == 1

    full_preview = client.post(
        "/merchant/stablecoin-refunds/preview",
        headers=merchant,
        json={"payment_id": payment["payment_id"], "amount": "219.00"},
    ).json()
    over = client.post(
        "/merchant/stablecoin-refunds",
        headers=merchant,
        json={
            "payment_id": payment["payment_id"],
            "amount": "219.00",
            "proposal_digest": full_preview["proposal_digest"],
            "idempotency_key": "stable-refund-over",
        },
    )
    assert over.status_code == 409
    assert "unrefunded" in over.json()["detail"]


def test_uncertain_stablecoin_refund_requires_explicit_reconciliation(engine_db):
    provider = FakeRefundProvider(uncertain=True)
    client = _client(engine_db, FakeFacilitator(), provider)
    payment = _complete_payment(client)
    merchant = {"X-Session-Id": client.post("/merchant/session").json()["session_id"]}
    proposal = client.post(
        "/merchant/stablecoin-refunds/preview",
        headers=merchant,
        json={"payment_id": payment["payment_id"], "amount": "10.00"},
    ).json()
    response = client.post(
        "/merchant/stablecoin-refunds",
        headers=merchant,
        json={
            "payment_id": payment["payment_id"],
            "amount": "10.00",
            "proposal_digest": proposal["proposal_digest"],
            "idempotency_key": "stable-refund-uncertain",
        },
    )
    assert response.status_code == 202
    assert response.json()["state"] == "reconciliation_required"

    resolved = client.post(
        f"/merchant/stablecoin-refunds/{response.json()['refund_id']}/reconcile",
        headers=merchant,
        json={
            "resolution": "confirmed_refunded",
            "transaction_hash": "0x" + "e" * 64,
            "note": "Treasury and RPC evidence agree",
        },
    )
    assert resolved.status_code == 200
    assert resolved.json()["state"] == "completed"
    assert resolved.json()["transaction_hash"] == "0x" + "e" * 64


def test_x402_quote_settles_and_commits_through_the_kernel(engine_db):
    facilitator = FakeFacilitator()
    client = _client(engine_db, facilitator)
    headers, quote, payment_required = _cart_and_quote(client)

    challenge = json.loads(base64.b64decode(payment_required))
    assert challenge["x402Version"] == 2
    assert challenge["accepts"][0]["amount"] == "219000000"

    response = client.post(
        f"/shopping/checkout/stablecoin/{quote['paymentId']}",
        headers={**headers, "PAYMENT-SIGNATURE": _signature(quote)},
        json={"quote_digest": quote["quoteDigest"]},
    )
    assert response.status_code == 200
    assert response.json()["state"] == "completed"
    assert response.json()["order_number"]
    assert response.json()["receipt"]["sealed"] is True
    settlement = json.loads(base64.b64decode(response.headers["PAYMENT-RESPONSE"]))
    assert settlement["transaction"] == "0x" + "a" * 64
    assert facilitator.verify_calls == 1
    assert facilitator.settle_calls == 1

    recovered = client.get(f"/shopping/payments/{quote['paymentId']}", headers=headers).json()
    assert recovered["order_number"] == response.json()["order_number"]
    assert recovered["receipt"]["sealed"] is True

    # A lost HTTP response is safe to retry: neither the facilitator nor the kernel
    # creates a second payment/order.
    retried = client.post(
        f"/shopping/checkout/stablecoin/{quote['paymentId']}",
        headers={**headers, "PAYMENT-SIGNATURE": _signature(quote)},
        json={"quote_digest": quote["quoteDigest"]},
    )
    assert retried.status_code == 200
    assert retried.json()["order_number"] == response.json()["order_number"]
    assert facilitator.verify_calls == 1
    assert facilitator.settle_calls == 1


def test_cart_change_invalidates_an_immutable_payment_quote(engine_db):
    facilitator = FakeFacilitator()
    client = _client(engine_db, facilitator)
    headers, quote, _ = _cart_and_quote(client)
    client.post(
        "/shopping/cart/add",
        headers=headers,
        json={"product_id": "TENT-RIDGE-GRN", "quantity": 1},
    )

    response = client.post(
        f"/shopping/checkout/stablecoin/{quote['paymentId']}",
        headers={**headers, "PAYMENT-SIGNATURE": _signature(quote)},
        json={"quote_digest": quote["quoteDigest"]},
    )
    assert response.status_code == 409
    assert "cart changed" in response.json()["detail"]
    assert facilitator.verify_calls == 0
    assert facilitator.settle_calls == 0


def test_a_cart_can_have_only_one_nonterminal_payment_quote(engine_db):
    client = _client(engine_db, FakeFacilitator())
    headers, first, _ = _cart_and_quote(client)
    duplicate = client.post(
        "/shopping/checkout/stablecoin/quote",
        headers=headers,
        json={"shipping_address": ADDRESS, "payer_address": PAYER},
    )
    assert duplicate.status_code == 409
    assert first["paymentId"] in duplicate.json()["detail"]


def test_abandoned_pre_settlement_work_is_safely_resumed(engine_db, tmp_path):
    facilitator = FakeFacilitator()
    client = _client(engine_db, facilitator)
    headers, quote, _ = _cart_and_quote(client)
    with sqlite3.connect(tmp_path / "store.db") as connection:
        connection.execute(
            "UPDATE icommerce_stablecoin_payments SET state = 'verified', updated_at = ? "
            "WHERE payment_id = ?",
            ((datetime.now(UTC) - timedelta(minutes=2)).isoformat(), quote["paymentId"]),
        )

    response = client.post(
        f"/shopping/checkout/stablecoin/{quote['paymentId']}",
        headers={**headers, "PAYMENT-SIGNATURE": _signature(quote)},
        json={"quote_digest": quote["quoteDigest"]},
    )
    assert response.status_code == 200
    assert response.json()["state"] == "completed"
    assert facilitator.settle_calls == 1


def test_abandoned_settlement_moves_to_the_operator_recovery_queue(engine_db, tmp_path):
    client = _client(engine_db, FakeFacilitator())
    _, quote, _ = _cart_and_quote(client)
    with sqlite3.connect(tmp_path / "store.db") as connection:
        connection.execute(
            "UPDATE icommerce_stablecoin_payments SET state = 'settling', updated_at = ? "
            "WHERE payment_id = ?",
            ((datetime.now(UTC) - timedelta(minutes=2)).isoformat(), quote["paymentId"]),
        )

    merchant = {"X-Session-Id": client.post("/merchant/session").json()["session_id"]}
    queue = client.get("/merchant/stablecoin-payments", headers=merchant)
    payment = next(
        item for item in queue.json()["payments"] if item["payment_id"] == quote["paymentId"]
    )
    assert payment["state"] == "reconciliation_required"
    assert "unknown external outcome" in payment["last_error"]


def test_unknown_settlement_is_never_blindly_retried(engine_db):
    facilitator = FakeFacilitator(settle_uncertain=True)
    client = _client(engine_db, facilitator)
    headers, quote, _ = _cart_and_quote(client)

    first = client.post(
        f"/shopping/checkout/stablecoin/{quote['paymentId']}",
        headers={**headers, "PAYMENT-SIGNATURE": _signature(quote)},
        json={"quote_digest": quote["quoteDigest"]},
    )
    assert first.status_code == 202
    assert first.json()["state"] == "reconciliation_required"
    assert facilitator.settle_calls == 1

    second = client.post(
        f"/shopping/checkout/stablecoin/{quote['paymentId']}",
        headers={**headers, "PAYMENT-SIGNATURE": _signature(quote)},
        json={"quote_digest": quote["quoteDigest"]},
    )
    assert second.status_code == 409
    assert facilitator.settle_calls == 1

    merchant = {"X-Session-Id": client.post("/merchant/session").json()["session_id"]}
    queue = client.get("/merchant/stablecoin-payments", headers=merchant)
    assert queue.status_code == 200
    assert quote["paymentId"] in {payment["payment_id"] for payment in queue.json()["payments"]}
    reconciled = client.post(
        f"/merchant/stablecoin-payments/{quote['paymentId']}/reconcile",
        headers=merchant,
        json={
            "resolution": "confirmed_settled",
            "transaction_hash": "0x" + "b" * 64,
            "note": "Verified against provider and Base RPC.",
        },
    )
    assert reconciled.status_code == 200
    assert reconciled.json()["state"] == "completed"
    assert reconciled.json()["order_number"]
    assert facilitator.settle_calls == 1


def test_payment_status_is_scoped_to_the_shopping_session(engine_db):
    client = _client(engine_db, FakeFacilitator())
    _, quote, _ = _cart_and_quote(client)
    other = {"X-Session-Id": client.post("/shopping/session").json()["session_id"]}
    response = client.get(f"/shopping/payments/{quote['paymentId']}", headers=other)
    assert response.status_code == 404


def test_invalid_facilitator_payer_does_not_settle(engine_db):
    facilitator = FakeFacilitator(payer="0x4444444444444444444444444444444444444444")
    client = _client(engine_db, facilitator)
    headers, quote, _ = _cart_and_quote(client)
    response = client.post(
        f"/shopping/checkout/stablecoin/{quote['paymentId']}",
        headers={**headers, "PAYMENT-SIGNATURE": _signature(quote)},
        json={"quote_digest": quote["quoteDigest"]},
    )
    assert response.status_code == 409
    assert facilitator.verify_calls == 1
    assert facilitator.settle_calls == 0


@pytest.mark.parametrize(
    ("operation", "response", "expected"),
    [
        ("verify", {"isValid": True, "payer": PAYER}, True),
        (
            "settle",
            {"success": True, "payer": PAYER, "transaction": "0x" + "d" * 64},
            True,
        ),
    ],
)
async def test_http_facilitator_uses_the_x402_v2_contract(operation, response, expected):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=response)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    facilitator = HttpX402Facilitator(_config(), http=http)
    payload = {"x402Version": 2, "payload": {"signature": "0x" + "a" * 130}}
    requirement = {"scheme": "exact", "network": "eip155:8453", "amount": "10"}
    result = await getattr(facilitator, operation)(payload, requirement)

    assert result.success is expected
    assert seen[0].url == f"https://facilitator.example/{operation}"
    assert seen[0].headers["user-agent"] == "icommerce-agents/x402-v2"
    assert json.loads(seen[0].content) == {
        "x402Version": 2,
        "paymentPayload": payload,
        "paymentRequirements": requirement,
    }
    await facilitator.aclose()
    assert not http.is_closed, "an injected shared client must remain owned by its caller"
    await http.aclose()


async def test_http_facilitator_treats_timeout_and_invalid_json_as_uncertain():
    outcomes = [
        httpx.ConnectTimeout("timeout"),
        httpx.Response(200, content=b"not json"),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        facilitator = HttpX402Facilitator(_config(), http=http)
        for operation in ("verify", "settle"):
            with pytest.raises(FacilitatorUncertain, match=operation):
                await getattr(facilitator, operation)({}, {})


async def test_http_refund_provider_binds_idempotency_and_keeps_credentials_server_side():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={
                "success": True,
                "transaction": "0x" + "f" * 64,
                "network": "eip155:8453",
            },
        )

    config = StablecoinConfig(
        **{
            **_config(refunds=True).__dict__,
            "refund_bearer_token": "server-secret",
        }
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        provider = HttpStablecoinRefundProvider(config, http=http)
        result = await provider.refund({"refundId": "rfnd_1"}, "refund-key-1")

    assert result.success is True
    assert seen[0].url == "https://treasury.example/refunds"
    assert seen[0].headers["idempotency-key"] == "refund-key-1"
    assert seen[0].headers["authorization"] == "Bearer server-secret"
    assert json.loads(seen[0].content) == {"refundId": "rfnd_1"}


def test_manual_payment_reconciliation_requires_a_dedicated_permission(engine_db):
    auth = AuthConfig(
        mode="jwt",
        issuer="https://identity.example.test",
        audience="icommerce-host",
        hs256_secret=AUTH_SECRET,
    )
    client = TestClient(
        create_app(
            engine_db("store.db"),
            auth_config=auth,
            stablecoin_config=_config(),
            stablecoin_facilitator=FakeFacilitator(),
        )
    )
    now = datetime.now(UTC)
    token = jwt.encode(
        {
            "iss": auth.issuer,
            "aud": auth.audience,
            "sub": "operator:payments",
            "iat": now,
            "exp": now + timedelta(minutes=5),
            "roles": ["merchant"],
            "store_id": "store:acme",
        },
        AUTH_SECRET,
        algorithm="HS256",
    )
    headers = {"Authorization": f"Bearer {token}"}
    session = client.post("/merchant/session", headers=headers)
    headers["X-Session-Id"] = session.json()["session_id"]

    response = client.post(
        "/merchant/stablecoin-payments/missing/reconcile",
        headers=headers,
        json={"resolution": "confirmed_not_settled", "note": "Checked provider logs."},
    )
    assert response.status_code == 403
    assert response.json()["detail"] == "payment reconciliation access required"


def test_a_cart_for_more_than_the_store_holds_is_not_quoted(engine_db):
    """Refused before any payment challenge is issued: a shopper should not be able to
    pay for stock the store does not have."""
    facilitator = FakeFacilitator()
    client = _client(engine_db, facilitator)
    headers = {"X-Session-Id": client.post("/shopping/session").json()["session_id"]}
    client.post(
        "/shopping/cart/add", headers=headers, json={"product_id": "STOVE-TRAIL-1", "quantity": 1}
    )

    quote = client.post(
        "/shopping/checkout/stablecoin/quote",
        headers=headers,
        json={"shipping_address": ADDRESS, "payer_address": PAYER},
    )

    assert quote.status_code == 409
    assert quote.json()["detail"]["error_code"] == "cart.insufficient_stock"
    assert facilitator.verify_calls == 0


def _settle_after_the_stock_was_taken(engine_db, tmp_path, refund_provider=None):
    """A shopper is quoted for one tent; someone else buys every tent; the shopper pays."""
    from engine_backend.store import EngineStore

    # Read from a throwaway copy of the same seeded template, so no second handle is
    # open on the file the host is about to use.
    peek = EngineStore(engine_db("peek.db"))
    available = int(peek.commerce.inventory.get_stock("TENT-RIDGE-GRN").total_available)
    assert 1 < available <= 24

    facilitator = FakeFacilitator()
    client = _client(engine_db, facilitator, refund_provider)
    headers, quote, _ = _cart_and_quote(client)
    with sqlite3.connect(tmp_path / "store.db") as connection:
        orders_before = connection.execute("SELECT count(*) FROM orders").fetchone()[0]
    # The shopper takes so long to sign that the cart's hold on its stock lapses, and
    # everything in stock is then bought by someone else.
    context = client.app.state.context
    cart_id = context.storefront.session_cart_id(headers["X-Session-Id"])
    asyncio.run(context.storefront.release_cart_holds(cart_id))
    other = {"X-Session-Id": client.post("/shopping/session").json()["session_id"]}
    added = client.post(
        "/shopping/cart/add",
        headers=other,
        json={"product_id": "TENT-RIDGE-GRN", "quantity": available},
    )
    assert added.status_code == 200
    taken = client.post("/shopping/checkout", headers=other)
    assert taken.status_code == 200, taken.text

    response = client.post(
        f"/shopping/checkout/stablecoin/{quote['paymentId']}",
        headers={**headers, "PAYMENT-SIGNATURE": _signature(quote)},
        json={"quote_digest": quote["quoteDigest"]},
    )

    return client, facilitator, headers, quote, response, orders_before


def _payment_state(client: TestClient, merchant: dict[str, str], payment_id: str) -> str:
    queue = client.get("/merchant/stablecoin-payments", headers=merchant).json()["payments"]
    return next(item for item in queue if item["payment_id"] == payment_id)["state"]


def _order_count(tmp_path) -> int:
    with sqlite3.connect(tmp_path / "store.db") as connection:
        return connection.execute("SELECT count(*) FROM orders").fetchone()[0]


def test_a_settled_payment_whose_stock_was_taken_goes_to_the_operator_not_an_oversell(
    engine_db, tmp_path
):
    """Stock can go between a quote and its settlement. The money has moved by then, so
    the choice is an order the store cannot fill or a payment an operator must resolve;
    this is the second."""
    client, facilitator, _, quote, response, orders_before = _settle_after_the_stock_was_taken(
        engine_db, tmp_path
    )

    assert response.status_code != 200
    assert facilitator.settle_calls == 1
    merchant = {"X-Session-Id": client.post("/merchant/session").json()["session_id"]}
    assert _payment_state(client, merchant, quote["paymentId"]) == "reconciliation_required"
    assert _order_count(tmp_path) == orders_before + 1  # the other shopper's order only


def test_reconciliation_does_not_complete_a_cart_that_changed_after_it_was_paid_for(
    engine_db, tmp_path
):
    """A parked payment still points at a live cart the shopper can edit. Reconciling it
    must not turn a payment for one thing into an order for another."""
    client, _, headers, quote, _, orders_before = _settle_after_the_stock_was_taken(
        engine_db, tmp_path
    )
    # The shopper swaps the tent they paid for, which is gone, for one that is in stock.
    # Removal has no HTTP route; it is the shopping agent's `remove_from_cart` tool.
    context = client.app.state.context
    session = context.bound_shopping_context(headers["X-Session-Id"])
    asyncio.run(context.storefront.remove_from_cart(session, "TENT-RIDGE-GRN"))
    swapped = client.post(
        "/shopping/cart/add",
        headers=headers,
        json={"product_id": "TENT-RIDGE-TAN", "quantity": 1},
    )
    assert swapped.status_code == 200
    assert [item["product_id"] for item in swapped.json()["items"]] == ["TENT-RIDGE-TAN"]

    merchant = {"X-Session-Id": client.post("/merchant/session").json()["session_id"]}
    reconciled = client.post(
        f"/merchant/stablecoin-payments/{quote['paymentId']}/reconcile",
        headers=merchant,
        json={"resolution": "confirmed_settled", "note": "Verified against Base RPC."},
    )

    assert reconciled.status_code != 200
    assert _payment_state(client, merchant, quote["paymentId"]) == "reconciliation_required"
    assert _order_count(tmp_path) == orders_before + 1  # still only the other shopper's


def test_a_parked_payment_whose_cart_is_unchanged_still_completes_on_reconciliation(engine_db):
    """The paid-cart check must not refuse the cart it was quoted for: an earlier
    attempt has already written the shipping address onto it."""
    facilitator = FakeFacilitator()
    client = _client(engine_db, facilitator)
    headers, quote, _ = _cart_and_quote(client)
    kernel = client.app.state.context.kernel
    execute = kernel.execute

    async def fail_once(*args, **kwargs):
        kernel.execute = execute
        raise RuntimeError("kernel unavailable")

    kernel.execute = fail_once
    failed = client.post(
        f"/shopping/checkout/stablecoin/{quote['paymentId']}",
        headers={**headers, "PAYMENT-SIGNATURE": _signature(quote)},
        json={"quote_digest": quote["quoteDigest"]},
    )
    assert failed.status_code != 200
    merchant = {"X-Session-Id": client.post("/merchant/session").json()["session_id"]}
    assert _payment_state(client, merchant, quote["paymentId"]) == "reconciliation_required"

    reconciled = client.post(
        f"/merchant/stablecoin-payments/{quote['paymentId']}/reconcile",
        headers=merchant,
        json={"resolution": "confirmed_settled", "note": "Verified against Base RPC."},
    )

    assert reconciled.status_code == 200, reconciled.text
    assert reconciled.json()["state"] == "completed"
    assert facilitator.settle_calls == 1


def _refund(client, merchant, payment_id, amount, key):
    preview = client.post(
        "/merchant/stablecoin-refunds/preview",
        headers=merchant,
        json={"payment_id": payment_id, "amount": amount},
    )
    if preview.status_code != 200:
        return preview
    return client.post(
        "/merchant/stablecoin-refunds",
        headers=merchant,
        json={
            "payment_id": payment_id,
            "amount": amount,
            "proposal_digest": preview.json()["proposal_digest"],
            "idempotency_key": key,
        },
    )


def test_a_settled_payment_that_cannot_be_filled_is_closed_and_refunded(engine_db, tmp_path):
    """Money moved, the stock is gone and is not coming back. The operator has to be able
    to end it: close the payment so it can never become an order, and send the money back."""
    provider = FakeRefundProvider()
    client, _, _, quote, _, orders_before = _settle_after_the_stock_was_taken(
        engine_db, tmp_path, provider
    )
    payment_id = quote["paymentId"]
    merchant = {"X-Session-Id": client.post("/merchant/session").json()["session_id"]}

    # While it is still waiting on the operator it might yet become an order: no refund.
    assert _refund(client, merchant, payment_id, "219.00", "early").status_code == 409

    closed = client.post(
        f"/merchant/stablecoin-payments/{payment_id}/reconcile",
        headers=merchant,
        json={"resolution": "settled_unfulfilled", "note": "Stock gone; refunding in full."},
    )
    assert closed.status_code == 200, closed.text
    assert closed.json()["state"] == "failed"
    assert closed.json()["transaction_hash"]
    assert closed.json()["refundable"] is True
    assert closed.json()["order_number"] is None

    refunded = _refund(client, merchant, payment_id, "219.00", "unfulfilled-1")
    assert refunded.status_code == 200, refunded.text
    assert refunded.json()["state"] == "completed"
    assert provider.calls[0][0]["to"] == PAYER
    assert len(provider.calls) == 1

    # Closed is final: it cannot be reopened into an order, and it cannot be paid twice.
    reopened = client.post(
        f"/merchant/stablecoin-payments/{payment_id}/reconcile",
        headers=merchant,
        json={"resolution": "confirmed_settled", "note": "Trying to complete it anyway."},
    )
    assert reopened.status_code == 409
    assert _refund(client, merchant, payment_id, "219.00", "unfulfilled-2").status_code == 409
    assert _order_count(tmp_path) == orders_before + 1  # only the other shopper's order
    # The operator can still see it, with the settlement that makes it refundable.
    listed = client.get("/merchant/stablecoin-payments", headers=merchant).json()["payments"]
    assert payment_id in {item["payment_id"] for item in listed}


def test_a_payment_that_never_settled_is_not_refundable(engine_db):
    """`failed` covers both "no money moved" and "moved but unfulfilled"; only a recorded
    settlement transaction separates them, and only that one may be refunded."""
    provider = FakeRefundProvider()
    client = _client(engine_db, FakeFacilitator(), provider)
    headers, quote, _ = _cart_and_quote(client)
    added = client.post(
        "/shopping/cart/add", headers=headers, json={"product_id": "TENT-RIDGE-TAN"}
    )
    assert added.status_code == 200
    changed = client.post(
        f"/shopping/checkout/stablecoin/{quote['paymentId']}",
        headers={**headers, "PAYMENT-SIGNATURE": _signature(quote)},
        json={"quote_digest": quote["quoteDigest"]},
    )
    assert changed.status_code == 409  # cart changed after quote: failed before settling
    merchant = {"X-Session-Id": client.post("/merchant/session").json()["session_id"]}

    refused = _refund(client, merchant, quote["paymentId"], "219.00", "never-settled")

    assert refused.status_code == 409
    assert provider.calls == []


def test_an_unknown_settlement_cannot_be_closed_as_unfulfilled_without_a_transaction(engine_db):
    client = _client(engine_db, FakeFacilitator(settle_uncertain=True), FakeRefundProvider())
    headers, quote, _ = _cart_and_quote(client)
    uncertain = client.post(
        f"/shopping/checkout/stablecoin/{quote['paymentId']}",
        headers={**headers, "PAYMENT-SIGNATURE": _signature(quote)},
        json={"quote_digest": quote["quoteDigest"]},
    )
    assert uncertain.status_code == 202
    merchant = {"X-Session-Id": client.post("/merchant/session").json()["session_id"]}

    closed = client.post(
        f"/merchant/stablecoin-payments/{quote['paymentId']}/reconcile",
        headers=merchant,
        json={"resolution": "settled_unfulfilled", "note": "No evidence of settlement."},
    )

    assert closed.status_code == 422


def test_a_quoted_cart_keeps_its_stock_while_the_shopper_signs(engine_db):
    """The hold is what makes a parked payment the exception: while it lasts, nobody
    else can buy the units a shopper has been quoted for."""
    facilitator = FakeFacilitator()
    client = _client(engine_db, facilitator)
    headers, quote, _ = _cart_and_quote(client)
    other = {"X-Session-Id": client.post("/shopping/session").json()["session_id"]}
    added = client.post(
        "/shopping/cart/add", headers=other, json={"product_id": "TENT-RIDGE-GRN", "quantity": 24}
    )
    assert added.status_code == 200
    assert client.post("/shopping/checkout", headers=other).status_code == 409

    settled = client.post(
        f"/shopping/checkout/stablecoin/{quote['paymentId']}",
        headers={**headers, "PAYMENT-SIGNATURE": _signature(quote)},
        json={"quote_digest": quote["quoteDigest"]},
    )

    assert settled.status_code == 200, settled.text
    assert settled.json()["state"] == "completed"


# -- Found in review ------------------------------------------------------------------


def _settle(client, headers, quote):
    return client.post(
        f"/shopping/checkout/stablecoin/{quote['paymentId']}",
        headers={**headers, "PAYMENT-SIGNATURE": _signature(quote)},
        json={"quote_digest": quote["quoteDigest"]},
    )


def _merchant(client) -> dict[str, str]:
    return {"X-Session-Id": client.post("/merchant/session").json()["session_id"]}


def _orders_in(client) -> int:
    return (
        client.app.state.context.store.readonly_sql()
        .execute("SELECT count(*) FROM orders")
        .fetchone()[0]
    )


def test_a_payment_whose_order_was_placed_is_completed_not_parked_for_refund(engine_db):
    """The order took the last unit, then the host failed to record the outcome. The
    retry must find that order, not check stock the order itself consumed."""
    client = _client(engine_db, FakeFacilitator())
    commerce = client.app.state.context.store.commerce
    available = int(commerce.inventory.get_stock("TENT-RIDGE-GRN").total_available)
    commerce.inventory.adjust("TENT-RIDGE-GRN", -(available - 1), "leave one")
    headers, quote, _ = _cart_and_quote(client)
    payments = client.app.state.context.stablecoin_payments
    real = payments.transition
    before = _orders_in(client)

    async def loses_the_outcome(payment_id, session_id, expected, state, **fields):
        if state == "completed":
            payments.transition = real
            raise RuntimeError("host lost the outcome")
        return await real(payment_id, session_id, expected, state, **fields)

    payments.transition = loses_the_outcome
    assert _settle(client, headers, quote).status_code == 202
    merchant = _merchant(client)
    assert _payment_state(client, merchant, quote["paymentId"]) == "reconciliation_required"
    assert _orders_in(client) == before + 1

    reconciled = client.post(
        f"/merchant/stablecoin-payments/{quote['paymentId']}/reconcile",
        headers=merchant,
        json={"resolution": "confirmed_settled", "note": "Verified against Base RPC."},
    )

    assert reconciled.status_code == 200, reconciled.text
    assert reconciled.json()["state"] == "completed"
    assert reconciled.json()["order_number"]
    assert _orders_in(client) == before + 1, "the order is found, not placed again"


def test_a_cart_that_was_already_ordered_is_not_quoted(engine_db):
    client = _client(engine_db, FakeFacilitator())
    headers = {"X-Session-Id": client.post("/shopping/session").json()["session_id"]}
    client.post(
        "/shopping/cart/add", headers=headers, json={"product_id": "TENT-RIDGE-GRN", "quantity": 1}
    )
    assert client.post("/shopping/checkout", headers=headers).status_code == 200

    quote = client.post(
        "/shopping/checkout/stablecoin/quote",
        headers=headers,
        json={"shipping_address": ADDRESS, "payer_address": PAYER},
    )

    assert quote.status_code == 409


def _parked_after_settlement(engine_db):
    client = _client(engine_db, FakeFacilitator())
    headers, quote, _ = _cart_and_quote(client)
    kernel = client.app.state.context.kernel
    execute = kernel.execute

    async def fail_once(*args, **kwargs):
        kernel.execute = execute
        raise RuntimeError("kernel unavailable")

    kernel.execute = fail_once
    assert _settle(client, headers, quote).status_code != 200
    return client, headers, quote


def test_a_cart_with_a_settled_transfer_cannot_be_checked_out_another_way(engine_db):
    client, headers, quote = _parked_after_settlement(engine_db)
    before = _orders_in(client)

    refused = client.post("/shopping/checkout", headers=headers)

    assert refused.status_code == 409
    assert refused.json()["detail"]["error_code"] == "cart.payment_in_progress"
    assert _orders_in(client) == before


def test_reconciling_a_payment_whose_session_has_ended_is_refused_not_an_error(engine_db):
    client, headers, quote = _parked_after_settlement(engine_db)
    assert client.post("/shopping/session/end", headers=headers).status_code in (200, 204)
    merchant = _merchant(client)

    reconciled = client.post(
        f"/merchant/stablecoin-payments/{quote['paymentId']}/reconcile",
        headers=merchant,
        json={"resolution": "confirmed_settled", "note": "Verified against Base RPC."},
    )

    assert reconciled.status_code == 409, reconciled.text
    assert "session" in reconciled.json()["detail"]


def test_a_settled_payment_that_finds_the_host_busy_is_not_parked(engine_db):
    from fastapi import HTTPException

    client = _client(engine_db, FakeFacilitator())
    headers, quote, _ = _cart_and_quote(client)
    context = client.app.state.context
    real = context.commit_cart

    async def busy(**_):
        context.commit_cart = real
        raise HTTPException(status_code=503, detail="inventory commit is busy")

    context.commit_cart = busy
    assert _settle(client, headers, quote).status_code == 503
    state = _payment_state(client, _merchant(client), quote["paymentId"])
    assert state == "checkout_committing", "not parked for the operator"

    again = _settle(client, headers, quote)

    assert again.status_code == 200, again.text
