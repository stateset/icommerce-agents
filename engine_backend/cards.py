"""Card checkout through a hosted payment page.

The shopper pays on the provider's page (Stripe Checkout), so no card data reaches this
host. What this module owns is the record of each attempt and the two facts the host
needs before it will place an order: that the provider really said so (a signed
webhook), and that what was paid is what this cart cost when the shopper left to pay.

It does not place orders. The host commits the cart through the same guarded path as
every other checkout; see ``HostContext.complete_card_payment``.

States::

    pending -> paid -> committing -> completed
                 \\                \\-> paid_unfulfilled -> refunding -> refunded
                  \\-> paid_unfulfilled   (wrong amount)        \\-> committing (retry)
    pending -> expired | failed

``paid_unfulfilled`` is money the store holds with no order behind it: the stock went,
or the cart changed, after the shopper left to pay. It is the operator's to refund or,
once the cause is fixed, to retry.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol
from urllib.parse import urlparse
from uuid import uuid4

import httpx

from engine_backend.stablecoins import PaymentConflict, PaymentNotFound, _env_bool, _iso, _utcnow
from engine_backend.stablecoins import digest as digest
from engine_backend.store import EngineStore

PROVIDER = "stripe"
SIGNATURE_TOLERANCE_SECONDS = 300
# Stripe will not create a Checkout Session that expires less than 30 minutes out.
SESSION_MINUTES = 31
# Currencies whose smallest unit is not one hundredth. Refused rather than mis-charged.
_NOT_TWO_DECIMAL = frozenset(
    "bif clp djf gnf jpy kmf krw mga pyg rwf ugx vnd vuv xaf xof xpf bhd jod kwd omr tnd".split()
)
# A payment in one of these states still has a claim on its cart.
# A commit takes well under a second; one still "committing" after this was abandoned.
COMMIT_STALE_SECONDS = 120
# The provider retries a webhook the host was too busy for; after this long it has
# stopped, and a payment still only "paid" is nobody's to finish but the operator's.
PAID_STALE_SECONDS = 3600
# Prefix of ``last_error`` on a payment the provider reported for a different amount or
# currency than was asked. Such a payment can be refunded, never ordered.
AMOUNT_MISMATCH = "amount mismatch: "
# Prefix of ``last_error`` once a refund has been asked for and refused. The operator
# decided this money goes back, and a refusal is not always the last word on whether
# some of it did, so such a payment can be refunded again, never ordered.
REFUND_REFUSED = "refund refused: "


def amount_mismatched(payment: dict[str, Any]) -> bool:
    return str(payment.get("last_error") or "").startswith(AMOUNT_MISMATCH)


def _older_than(payment: dict[str, Any], seconds: int) -> bool:
    return datetime.fromisoformat(payment["updated_at"]) < _utcnow() - timedelta(seconds=seconds)


def refund_allowed(payment: dict[str, Any]) -> bool:
    """A parked payment, or a refund that was started and never heard back from: the
    refund's idempotency key makes asking again safe."""
    return payment["state"] == "paid_unfulfilled" or (
        payment["state"] == "refunding" and _older_than(payment, COMMIT_STALE_SECONDS)
    )


def retry_allowed(payment: dict[str, Any]) -> bool:
    return (
        payment["state"] == "paid_unfulfilled"
        and not amount_mismatched(payment)
        and not str(payment.get("last_error") or "").startswith(REFUND_REFUSED)
    )


_IN_FLIGHT = ("paid", "committing", "paid_unfulfilled", "refunding")
_OPERATOR_VISIBLE = ("paid", "committing", "completed", "paid_unfulfilled", "refunding", "refunded")


class CardProviderError(RuntimeError):
    """The provider refused the request, or could not be reached."""


class CardProviderUnreachable(CardProviderError):
    """No answer from the provider, so whether it acted is unknown."""


class CardProviderRefused(CardProviderError):
    """The provider answered and said no: it did not do what was asked. ``code`` is
    its machine-readable reason, when it gave one."""

    def __init__(self, message: str, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class CheckoutSession:
    id: str
    url: str


@dataclass(frozen=True)
class CardConfig:
    enabled: bool = False
    secret_key: str = ""
    webhook_secret: str = ""
    success_url: str = ""
    cancel_url: str = ""
    # Stripe itself, unless pointed at a local stand-in (stripe-mock) for testing.
    api_base: str = "https://api.stripe.com"

    @classmethod
    def from_env(cls) -> CardConfig:
        return cls(
            enabled=_env_bool("ICOMMERCE_CARD_CHECKOUT_ENABLED"),
            secret_key=os.getenv("STRIPE_SECRET_KEY", "").strip(),
            webhook_secret=os.getenv("STRIPE_WEBHOOK_SECRET", "").strip(),
            success_url=os.getenv("ICOMMERCE_CARD_SUCCESS_URL", "").strip(),
            cancel_url=os.getenv("ICOMMERCE_CARD_CANCEL_URL", "").strip(),
            api_base=os.getenv("STRIPE_API_BASE", "https://api.stripe.com").strip().rstrip("/"),
        )

    def validate(self) -> None:
        if not self.enabled:
            return
        if not self.secret_key.startswith(("sk_", "rk_")):
            raise ValueError(
                "STRIPE_SECRET_KEY must be a Stripe secret or restricted key (sk_... or rk_...)"
            )
        if not self.webhook_secret.startswith("whsec_"):
            raise ValueError("STRIPE_WEBHOOK_SECRET must be a webhook signing secret (whsec_...)")
        for name, value in (
            ("ICOMMERCE_CARD_SUCCESS_URL", self.success_url),
            ("ICOMMERCE_CARD_CANCEL_URL", self.cancel_url),
        ):
            parsed = urlparse(value)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                raise ValueError(f"{name} must be an http(s) URL the shopper is returned to")
        base = urlparse(self.api_base)
        local = base.hostname in ("127.0.0.1", "localhost", "::1")
        if not (base.scheme == "https" or (base.scheme == "http" and local)) or not base.netloc:
            # The secret key is sent to this address on every call.
            raise ValueError("STRIPE_API_BASE must be https, or http on this machine for testing")


class CardProvider(Protocol):
    async def create_checkout(
        self,
        *,
        payment_id: str,
        amount_minor: int,
        currency: str,
        description: str,
        customer_email: str,
        success_url: str,
        cancel_url: str,
        expires_at: int,
    ) -> CheckoutSession: ...

    async def refund(
        self, *, payment_intent: str, amount_minor: int | None, idempotency_key: str
    ) -> str: ...

    async def aclose(self) -> None: ...


def verify_stripe_signature(
    body: bytes, header: str | None, secret: str, *, now: float | None = None
) -> None:
    """Raise ``ValueError`` unless ``header`` is Stripe's signature over ``body``.

    The header is ``t=<unix time>,v1=<hex>[,v1=<hex>...]``; the signed text is the
    timestamp, a dot, and the raw request body, under HMAC-SHA256 with the endpoint's
    signing secret. A timestamp outside the tolerance is refused so a captured request
    cannot be replayed later.
    """
    timestamp: int | None = None
    candidates: list[str] = []
    for part in (header or "").split(","):
        key, _, value = part.strip().partition("=")
        if key == "t":
            try:
                timestamp = int(value)
            except ValueError as error:
                raise ValueError("webhook signature timestamp is not a number") from error
        elif key == "v1":
            candidates.append(value)
    if timestamp is None or not candidates:
        raise ValueError("webhook signature header is missing or incomplete")
    current = time.time() if now is None else now
    if abs(current - timestamp) > SIGNATURE_TOLERANCE_SECONDS:
        raise ValueError("webhook signature timestamp is outside the tolerance")
    expected = hmac.new(
        secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256
    ).hexdigest()
    if not any(hmac.compare_digest(expected, candidate) for candidate in candidates):
        raise ValueError("webhook signature does not match")


class StripeCheckoutProvider:
    """Stripe's HTTP API, called directly: two endpoints, form-encoded."""

    def __init__(self, config: CardConfig, *, http: httpx.AsyncClient | None = None) -> None:
        self._secret_key = config.secret_key
        self._http = http or httpx.AsyncClient(timeout=20)
        self._base = config.api_base.rstrip("/")

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _post(self, path: str, form: dict[str, str], idempotency_key: str) -> dict[str, Any]:
        try:
            response = await self._http.post(
                f"{self._base}{path}",
                data=form,
                headers={
                    "Authorization": f"Bearer {self._secret_key}",
                    "Idempotency-Key": idempotency_key,
                },
            )
        except httpx.HTTPError as error:
            raise CardProviderUnreachable(
                f"could not reach the card provider: {type(error).__name__}"
            ) from error
        try:
            document = response.json()
        except ValueError as error:
            raise CardProviderError(
                f"card provider returned HTTP {response.status_code} without JSON"
            ) from error
        if response.status_code >= 400 or not isinstance(document, dict):
            problem = document.get("error") if isinstance(document, dict) else None
            problem = problem if isinstance(problem, dict) else {}
            message = str(
                problem.get("message") or f"card provider returned HTTP {response.status_code}"
            )
            # Only an answer about the request itself is a definite "no": 400 (invalid),
            # 402 (could not be carried out) or 404 (no such object), with the
            # provider's own error body. A 5xx can follow a request it carried out; a
            # 409 means the same request is still in progress under this idempotency
            # key; a 401, 403 or 429 is about this deployment's key or rate, and says
            # nothing about the request.
            definite = response.status_code in (400, 402, 404)
            if definite and problem:
                raise CardProviderRefused(message, code=problem.get("code"))
            raise CardProviderError(message)
        return document

    async def create_checkout(
        self,
        *,
        payment_id: str,
        amount_minor: int,
        currency: str,
        description: str,
        customer_email: str,
        success_url: str,
        cancel_url: str,
        expires_at: int,
    ) -> CheckoutSession:
        document = await self._post(
            "/v1/checkout/sessions",
            {
                "mode": "payment",
                "success_url": success_url,
                "cancel_url": cancel_url,
                "client_reference_id": payment_id,
                "customer_email": customer_email,
                "expires_at": str(expires_at),
                "metadata[payment_id]": payment_id,
                "payment_intent_data[metadata][payment_id]": payment_id,
                # One line for the whole cart: the amount is the engine's grand total,
                # so tax, shipping and discounts are never recomputed by the provider.
                "line_items[0][quantity]": "1",
                "line_items[0][price_data][currency]": currency,
                "line_items[0][price_data][unit_amount]": str(amount_minor),
                "line_items[0][price_data][product_data][name]": description,
            },
            f"checkout-{payment_id}",
        )
        session_id, url = document.get("id"), document.get("url")
        if not isinstance(session_id, str) or not isinstance(url, str):
            raise CardProviderError("card provider returned a session without an id or url")
        return CheckoutSession(id=session_id, url=url)

    async def refund(
        self, *, payment_intent: str, amount_minor: int | None, idempotency_key: str
    ) -> str:
        """``amount_minor`` of ``None`` returns whatever the payment actually took."""
        form = {"payment_intent": payment_intent}
        if amount_minor is not None:
            form["amount"] = str(amount_minor)
        document = await self._post("/v1/refunds", form, idempotency_key)
        refund_id = document.get("id")
        if not isinstance(refund_id, str):
            raise CardProviderError("card provider returned a refund without an id")
        return refund_id


def amount_in_minor_units(amount: str, currency: str) -> int:
    """``"219.00"`` USD -> ``21900``. Refuses anything that is not exactly representable."""
    if currency.lower() in _NOT_TWO_DECIMAL:
        raise ValueError(f"card checkout does not support {currency.upper()}")
    try:
        minor = Decimal(amount) * 100
    except InvalidOperation as error:
        raise ValueError("cart total is not a number") from error
    if minor != minor.to_integral_value() or minor <= 0:
        raise ValueError("cart total cannot be charged to a card exactly")
    return int(minor)


class CardLedger:
    """Transactional access to the adapter-owned card payment and audit tables."""

    def __init__(self, store: EngineStore) -> None:
        self.store = store

    @staticmethod
    def _event(
        connection: sqlite3.Connection, payment_id: str, event: str, detail: str | None = None
    ) -> None:
        connection.execute(
            "INSERT INTO icommerce_card_payment_events "
            "(payment_id, event, occurred_at, detail) VALUES (?, ?, ?, ?)",
            (payment_id, event, _iso(_utcnow()), detail),
        )

    @staticmethod
    def _get(
        connection: sqlite3.Connection, payment_id: str, session_id: str | None = None
    ) -> dict[str, Any]:
        sql = "SELECT * FROM icommerce_card_payments WHERE payment_id = ?"
        params: tuple[str, ...] = (payment_id,)
        if session_id is not None:
            sql += " AND session_id = ?"
            params = (payment_id, session_id)
        row = connection.execute(sql, params).fetchone()
        if row is None:
            raise PaymentNotFound(payment_id)
        return dict(row)

    def get(self, payment_id: str, session_id: str | None = None) -> dict[str, Any]:
        connection = self.store._control_connection()
        try:
            return self._get(connection, payment_id, session_id)
        finally:
            connection.close()

    def open(self, values: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        """Record a new attempt for a cart, or return the live one it would duplicate.

        Returns ``(payment, created)``. A pending attempt for the same cart contents and
        address that has a payment page and has not expired is reused; any other
        pending attempt for the cart is closed first. A cart with money already taken
        against it cannot start another.
        """
        connection = self.store._control_connection()
        try:
            connection.execute("BEGIN IMMEDIATE")
            now = _utcnow()
            rows = connection.execute(
                "SELECT * FROM icommerce_card_payments WHERE cart_id = ? "
                "AND state IN ('pending', 'paid', 'committing', 'paid_unfulfilled', 'refunding')",
                (values["cart_id"],),
            ).fetchall()
            for row in rows:
                if row["state"] in _IN_FLIGHT:
                    raise PaymentConflict(
                        f"cart already has a card payment in progress ({row['payment_id']})"
                    )
                reusable = (
                    row["cart_digest"] == values["cart_digest"]
                    and row["shipping_address_json"] == values["shipping_address_json"]
                    and row["checkout_url"] is not None
                    and datetime.fromisoformat(row["expires_at"]) > now
                )
                if reusable:
                    connection.rollback()
                    return dict(row), False
                connection.execute(
                    "UPDATE icommerce_card_payments SET state = 'expired', updated_at = ? "
                    "WHERE payment_id = ?",
                    (_iso(now), row["payment_id"]),
                )
                self._event(connection, row["payment_id"], "superseded")
            columns = ", ".join(values)
            placeholders = ", ".join("?" for _ in values)
            connection.execute(
                f"INSERT INTO icommerce_card_payments ({columns}) VALUES ({placeholders})",
                tuple(values.values()),
            )
            self._event(connection, values["payment_id"], "started")
            connection.commit()
            return self._get(connection, values["payment_id"]), True
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def transition(
        self,
        payment_id: str,
        expected: set[str],
        state: str,
        *,
        event: str | None = None,
        **fields: Any,
    ) -> dict[str, Any]:
        connection = self.store._control_connection()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = self._get(connection, payment_id)
            if row["state"] not in expected:
                raise PaymentConflict(f"card payment is {row['state']}")
            updates = {"state": state, "updated_at": _iso(_utcnow()), **fields}
            clause = ", ".join(f"{name} = ?" for name in updates)
            connection.execute(
                f"UPDATE icommerce_card_payments SET {clause} WHERE payment_id = ?",
                (*updates.values(), payment_id),
            )
            self._event(connection, payment_id, event or state, fields.get("last_error"))
            connection.commit()
            return self._get(connection, payment_id)
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def stranded(self, store_id: str, state: str, older_than_seconds: int) -> list[str]:
        """Payments left in ``state`` longer than it can legitimately last."""
        cutoff = _iso(_utcnow() - timedelta(seconds=older_than_seconds))
        connection = self.store._control_connection()
        try:
            rows = connection.execute(
                "SELECT payment_id FROM icommerce_card_payments "
                "WHERE store_id = ? AND state = ? AND updated_at < ?",
                (store_id, state, cutoff),
            ).fetchall()
            return [str(row[0]) for row in rows]
        finally:
            connection.close()

    def count_events(self, payment_id: str, event: str) -> int:
        connection = self.store._control_connection()
        try:
            row = connection.execute(
                "SELECT count(*) FROM icommerce_card_payment_events "
                "WHERE payment_id = ? AND event = ?",
                (payment_id, event),
            ).fetchone()
            return int(row[0])
        finally:
            connection.close()

    def in_flight_for_cart(self, cart_id: str) -> list[str]:
        """Payments that have taken money against ``cart_id`` and not yet ended in an
        order or a refund. Usually none or one; a superseded payment page stays
        payable at the provider, so there can be more."""
        connection = self.store._control_connection()
        try:
            marks = ", ".join("?" for _ in _IN_FLIGHT)
            rows = connection.execute(
                f"SELECT payment_id FROM icommerce_card_payments WHERE cart_id = ? "
                f"AND state IN ({marks})",
                (cart_id, *_IN_FLIGHT),
            ).fetchall()
            return [str(row[0]) for row in rows]
        finally:
            connection.close()

    def list_for_store(self, store_id: str, limit: int = 100) -> list[dict[str, Any]]:
        connection = self.store._control_connection()
        try:
            marks = ", ".join("?" for _ in _OPERATOR_VISIBLE)
            rows = connection.execute(
                f"SELECT * FROM icommerce_card_payments WHERE store_id = ? "
                f"AND state IN ({marks}) ORDER BY updated_at DESC LIMIT ?",
                (store_id, *_OPERATOR_VISIBLE, limit),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            connection.close()


class CardPayments:
    """Starts card payments, records what the provider reports, and refunds."""

    def __init__(
        self, store: EngineStore, config: CardConfig, provider: CardProvider | None = None
    ) -> None:
        self.store = store
        self.config = config
        self.ledger = CardLedger(store)
        self.provider = provider or (StripeCheckoutProvider(config) if config.enabled else None)

    async def aclose(self) -> None:
        if self.provider is not None:
            await self.provider.aclose()

    async def start(
        self,
        *,
        session_id: str,
        customer_id: str,
        customer_email: str,
        store_id: str,
        cart_id: str,
        cart_snapshot: dict[str, Any],
        shipping_address: dict[str, Any],
        description: str,
    ) -> dict[str, Any]:
        assert self.provider is not None
        amount = str(cart_snapshot["grand_total_exact"])
        currency = str(cart_snapshot["currency"]).lower()
        amount_minor = amount_in_minor_units(amount, currency)
        payment_id = f"card_{uuid4().hex}"
        now = _utcnow()
        expires = now + timedelta(minutes=SESSION_MINUTES)
        values = {
            "payment_id": payment_id,
            "session_id": session_id,
            "customer_id": customer_id,
            "store_id": store_id,
            "cart_id": cart_id,
            "cart_digest": digest(cart_snapshot),
            "shipping_address_json": json.dumps(
                shipping_address, sort_keys=True, separators=(",", ":")
            ),
            "amount": amount,
            "amount_minor": amount_minor,
            "currency": currency,
            "provider": PROVIDER,
            "state": "pending",
            "expires_at": _iso(expires),
            "created_at": _iso(now),
            "updated_at": _iso(now),
        }
        payment, created = await self.store.call(lambda _: self.ledger.open(values))
        if not created:
            return payment
        # The record exists before the provider is called, so a payment page can never
        # be paid without something here to match its webhook against.
        try:
            session = await self.provider.create_checkout(
                payment_id=payment_id,
                amount_minor=amount_minor,
                currency=currency,
                description=description,
                customer_email=customer_email,
                success_url=self.config.success_url.replace("{PAYMENT_ID}", payment_id),
                cancel_url=self.config.cancel_url.replace("{PAYMENT_ID}", payment_id),
                expires_at=int(expires.timestamp()),
            )
        except CardProviderError as error:
            await self.transition(payment_id, {"pending"}, "failed", last_error=str(error))
            raise
        return await self.transition(
            payment_id,
            {"pending"},
            "pending",
            event="page_created",
            provider_session_id=session.id,
            checkout_url=session.url,
        )

    async def get(self, payment_id: str, session_id: str | None = None) -> dict[str, Any]:
        return await self.store.call(lambda _: self.ledger.get(payment_id, session_id))

    async def transition(
        self, payment_id: str, expected: set[str], state: str, **fields: Any
    ) -> dict[str, Any]:
        return await self.store.call(
            lambda _: self.ledger.transition(payment_id, expected, state, **fields)
        )

    async def stranded(self, store_id: str, state: str, older_than_seconds: int) -> list[str]:
        return await self.store.call(
            lambda _: self.ledger.stranded(store_id, state, older_than_seconds)
        )

    async def in_flight_for_cart(self, cart_id: str) -> list[str]:
        return await self.store.call(lambda _: self.ledger.in_flight_for_cart(cart_id))

    async def list_for_operator(self, store_id: str) -> list[dict[str, Any]]:
        return await self.store.call(lambda _: self.ledger.list_for_store(store_id))

    async def record_paid(self, session: dict[str, Any]) -> dict[str, Any] | None:
        """Record a provider session reported as paid. Returns the payment when it is
        now ``paid`` and ready to commit, else ``None``.

        A payment that was closed here but paid anyway (the shopper kept an old page
        open) is still money received, so it is recorded rather than dropped.
        """
        payment_id = str((session.get("metadata") or {}).get("payment_id") or "")
        try:
            payment = await self.get(payment_id)
        except PaymentNotFound:
            return None
        if payment["provider_session_id"] not in (None, session.get("id")):
            return None
        if payment["state"] == "paid":
            return payment
        if payment["state"] not in ("pending", "expired", "failed"):
            return None  # already handled: a repeated delivery
        intent = session.get("payment_intent")
        fields = {
            "provider_session_id": session.get("id"),
            "provider_payment_intent": intent if isinstance(intent, str) else None,
        }
        matches = (
            session.get("amount_total") == payment["amount_minor"]
            and str(session.get("currency", "")).lower() == payment["currency"]
        )
        if not matches:
            await self.transition(
                payment_id,
                {payment["state"]},
                "paid_unfulfilled",
                last_error=(
                    f"{AMOUNT_MISMATCH}provider reported {session.get('amount_total')} "
                    f"{session.get('currency')}, expected {payment['amount_minor']} "
                    f"{payment['currency']}"
                ),
                **fields,
            )
            return None
        return await self.transition(payment_id, {payment["state"]}, "paid", **fields)

    async def record_expired(self, session: dict[str, Any]) -> None:
        payment_id = str((session.get("metadata") or {}).get("payment_id") or "")
        try:
            await self.transition(payment_id, {"pending"}, "expired")
        except (PaymentNotFound, PaymentConflict):
            return

    async def refund(self, payment_id: str, store_id: str) -> dict[str, Any]:
        """Return the whole of a payment that has no order behind it."""
        assert self.provider is not None
        payment = await self.get(payment_id)
        if payment["store_id"] != store_id:
            raise PaymentNotFound(payment_id)
        if not refund_allowed(payment):
            raise PaymentConflict(f"card payment is {payment['state']}, not awaiting a refund")
        if not payment["provider_payment_intent"]:
            raise PaymentConflict("the provider did not report a payment to refund")
        mismatched = amount_mismatched(payment)
        refusals = await self.store.call(
            lambda _: self.ledger.count_events(payment_id, "refund_refused")
        )
        # The key is the same for every attempt whose outcome is unknown, so a retry
        # after a lost response cannot refund twice. It changes only after a definite
        # refusal -- nothing was refunded, and the provider replays its stored answer
        # for a key it has seen, so the old key would repeat the refusal for a day
        # after its cause was put right.
        key = f"refund-{payment_id}" + (f"-{refusals + 1}" if refusals else "")
        # `last_error` is kept: it is what marks a payment as never to be ordered.
        await self.transition(payment_id, {payment["state"]}, "refunding")
        try:
            refund_id = await self.provider.refund(
                payment_intent=payment["provider_payment_intent"],
                # No amount returns whatever is left of what the payment took: right
                # for a payment of the wrong amount, and after a refusal, when part may
                # already have gone back in the provider's own dashboard.
                amount_minor=None if mismatched or refusals else payment["amount_minor"],
                idempotency_key=key,
            )
        except CardProviderRefused as error:
            if error.code == "charge_already_refunded":
                # An earlier attempt went through and its answer was lost.
                return await self.transition(
                    payment_id, {"refunding", "paid_unfulfilled"}, "refunded", last_error=None
                )
            # A definite refusal. Refundable again; never orderable (see REFUND_REFUSED).
            refusal = f"{REFUND_REFUSED}{error}"
            await self.transition(
                payment_id,
                {"refunding"},
                "paid_unfulfilled",
                event="refund_refused",
                last_error=(
                    f"{str(payment['last_error']).split(' | ')[0]} | {refusal}"
                    if mismatched
                    else refusal
                )[:500],
            )
            raise
        # Any other failure -- no answer, a 5xx, an error page -- leaves it unknown
        # whether the money went back. The payment stays `refunding`, which can be
        # refunded again under the same key once it is stale, and can never be ordered.
        return await self.transition(
            payment_id,
            # Another operator's attempt may have been refused meanwhile; the money
            # this call returned is returned either way.
            {"refunding", "paid_unfulfilled"},
            "refunded",
            refund_id=refund_id,
            last_error=None,
        )


def public_card_payment(payment: dict[str, Any], *, shopper: bool = False) -> dict[str, Any]:
    view = {
        "payment_id": payment["payment_id"],
        "state": payment["state"],
        "amount": payment["amount"],
        "currency": payment["currency"].upper(),
        "order_number": payment["order_number"],
        "expires_at": payment["expires_at"],
        "refundable": refund_allowed(payment),
        "retryable": retry_allowed(payment),
        "last_error": payment["last_error"],
        "updated_at": payment["updated_at"],
    }
    if shopper:
        view["checkout_url"] = payment["checkout_url"] if payment["state"] == "pending" else None
    else:
        view["cart_id"] = payment["cart_id"]
        view["provider_payment_intent"] = payment["provider_payment_intent"]
        view["refund_id"] = payment["refund_id"]
    return view
