"use client";

import { useEffect, useState } from "react";
import {
  checkout,
  fetchCardPayment,
  fetchStablecoinPayment,
  quoteStablecoin,
  settleStablecoin,
  startCardCheckout,
} from "../../lib/api";
import { connectWallet, signStablecoinPayment } from "../../lib/stablecoin";
import type { CartPayload, ShippingAddress } from "../../lib/types";

const CARD_PENDING_KEY = "icommerce.pendingCardPayment";
// How long a returning shopper's payment is polled before the page stops asking.
const CARD_POLL_LIMIT = 200; // every 3s: ten minutes
// How long an unpaid payment's wait is mentioned before the page goes quiet.
const CARD_PENDING_NOTICE_POLLS = 20; // a minute

/** The provider's payment page must be a secure web address (plain http only for a
 *  stand-in on this machine). The host supplies it, but the browser follows it. */
function safeCheckoutUrl(raw: string): string | null {
  try {
    const url = new URL(raw);
    const local = url.hostname === "localhost" || url.hostname === "127.0.0.1";
    return url.protocol === "https:" || (url.protocol === "http:" && local) ? url.toString() : null;
  } catch {
    return null;
  }
}

/** Formats one amount the host already gave us -- a number or an exact decimal string
 * -- for display. Never sums or multiplies: every total on this panel comes from the
 * engine (`subtotal_exact`/`grand_total_exact`/`total_exact` on `/shopping/cart/add`, or
 * the rounded `subtotal`/`line_total` a `cart_update` chat event carries). */
function displayAmount(value: number | string | null | undefined, currency = "USD"): string | null {
  if (value === null || value === undefined) return null;
  // The terminal display conversion: the engine's exact decimal string becomes a
  // JS number here, at the last step before formatting, and is never read back or
  // used in arithmetic.
  const amount = typeof value === "string" ? Number(value) : value;
  if (Number.isNaN(amount)) return null;
  return new Intl.NumberFormat("en-US", { style: "currency", currency }).format(amount);
}

export function CartPanel({
  cart,
  busy,
  stablecoinAvailable,
  cardAvailable = false,
  directCheckoutAvailable,
  sessionId,
  onPlaced,
  onLeave = (url: string) => window.location.assign(url),
}: {
  cart: CartPayload | null;
  busy: boolean;
  stablecoinAvailable: boolean;
  cardAvailable?: boolean;
  directCheckoutAvailable: boolean;
  sessionId: string | null;
  onPlaced?: () => void;
  /** Sends the shopper to the card provider's page. Replaceable so tests need not navigate. */
  onLeave?: (url: string) => void;
}) {
  const [placing, setPlacing] = useState<"direct" | "stablecoin" | "card" | null>(null);
  const [showStablecoin, setShowStablecoin] = useState(false);
  const [showCard, setShowCard] = useState(false);
  const [shipping, setShipping] = useState<ShippingAddress>({
    first_name: "",
    last_name: "",
    line1: "",
    city: "",
    state: "",
    postal_code: "",
    country: "US",
  });
  const [result, setResult] = useState<
    { ok: true; orderNumber: string; sealed: boolean; receiptId: string | null; transaction?: string | null; card?: boolean }
    | { ok: false; message: string }
    | null
  >(null);
  // What a returning shopper is told while their card payment is undecided. Kept apart
  // from `result` so it can never replace the outcome of a checkout.
  const [cardNotice, setCardNotice] = useState<string | null>(null);

  const items = cart?.items ?? [];
  const count = items.reduce((sum, item) => sum + item.quantity, 0);
  const currency = cart?.currency ?? "USD";
  const subtotal = displayAmount(cart?.subtotal_exact ?? cart?.subtotal ?? null, currency);

  useEffect(() => {
    if (!stablecoinAvailable || !sessionId) return;
    const raw = sessionStorage.getItem("icommerce.pendingStablecoinPayment");
    if (!raw) return;
    let pending: { paymentId: string; sessionId: string };
    try {
      pending = JSON.parse(raw) as { paymentId: string; sessionId: string };
    } catch {
      sessionStorage.removeItem("icommerce.pendingStablecoinPayment");
      return;
    }
    if (!pending.paymentId || !pending.sessionId) return;

    let cancelled = false;
    async function recover() {
      const response = await fetchStablecoinPayment(pending.paymentId, pending.sessionId);
      if (cancelled || !response.body) return;
      const payment = response.body;
      if (payment.state === "completed" && payment.order_number) {
        window.clearInterval(timer);
        sessionStorage.removeItem("icommerce.pendingStablecoinPayment");
        setResult({
          ok: true,
          orderNumber: payment.order_number,
          sealed: payment.receipt?.sealed ?? false,
          receiptId: payment.receipt?.receipt_id ?? null,
          transaction: payment.transaction_hash,
        });
        onPlaced?.();
      } else if (payment.state === "failed" || payment.state === "expired") {
        window.clearInterval(timer);
        sessionStorage.removeItem("icommerce.pendingStablecoinPayment");
        setResult({ ok: false, message: `Payment ${pending.paymentId} did not settle.` });
      } else if (payment.state === "reconciliation_required") {
        setResult({
          ok: false,
          message: `Payment ${pending.paymentId} needs merchant reconciliation. Do not pay again.`,
        });
      }
    }
    const timer = window.setInterval(() => void recover(), 5000);
    void recover();
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [onPlaced, sessionId, stablecoinAvailable]);

  // Coming Back to this page from the provider's can restore it exactly as it was left,
  // "Opening secure payment..." and all, with every checkout button disabled.
  useEffect(() => {
    const restore = (event: PageTransitionEvent) => {
      if (event.persisted) setPlacing(null);
    };
    window.addEventListener("pageshow", restore);
    return () => window.removeEventListener("pageshow", restore);
  }, []);

  // A shopper coming back from the card provider's page: the order is placed by the
  // provider's webhook, not by this page, so wait for the payment to say how it ended.
  useEffect(() => {
    if (!cardAvailable || !sessionId) return;
    const raw = sessionStorage.getItem(CARD_PENDING_KEY);
    if (!raw) return;
    let pending: { paymentId: string; sessionId: string };
    try {
      pending = JSON.parse(raw) as { paymentId: string; sessionId: string };
    } catch {
      sessionStorage.removeItem(CARD_PENDING_KEY);
      return;
    }
    if (!pending.paymentId || !pending.sessionId) return;

    let cancelled = false;
    let polls = 0;
    // Only this effect's own marker: a newer payment may have replaced it meanwhile.
    function forget() {
      if (sessionStorage.getItem(CARD_PENDING_KEY) === raw) {
        sessionStorage.removeItem(CARD_PENDING_KEY);
      }
    }
    function stop() {
      window.clearInterval(timer);
      forget();
      setCardNotice(null);
    }
    function finish(next: Parameters<typeof setResult>[0]) {
      stop();
      setResult(next);
    }
    async function recover() {
      polls += 1;
      const response = await fetchCardPayment(pending.paymentId, pending.sessionId);
      if (cancelled) return;
      if (response.status === 401 || response.status === 403 || response.status === 404) {
        // The session that started the payment is gone, so this page can no longer
        // ask. The payment itself is still on the store's record.
        finish({
          ok: false,
          message: `We could not check payment ${pending.paymentId} from this page. If you paid, the store has it on record. Do not pay again; contact the store with that payment number.`,
        });
        return;
      }
      const payment = response.body;
      if (!payment || typeof payment.state !== "string") {
        if (polls >= CARD_POLL_LIMIT) stop();
        return; // a passing failure: ask again
      }
      if (payment.state === "completed" && payment.order_number) {
        finish({ ok: true, orderNumber: payment.order_number, sealed: true, receiptId: null, card: true });
        onPlaced?.();
      } else if (payment.state === "expired" || payment.state === "failed") {
        finish({ ok: false, message: "The card payment was not completed. Nothing was charged." });
      } else if (payment.state === "paid_unfulfilled" || payment.state === "refunding") {
        setResult({
          ok: false,
          message: `Payment ${pending.paymentId} was received but the order could not be placed. The store will refund it. Do not pay again.`,
        });
      } else if (payment.state === "refunded") {
        finish({ ok: false, message: `Payment ${pending.paymentId} was refunded; no order was placed.` });
      } else if (polls >= CARD_POLL_LIMIT) {
        stop(); // the marker goes too, so a reload does not start this again
      } else if (payment.state === "pending" && polls > CARD_PENDING_NOTICE_POLLS) {
        // Still unpaid after a minute: most likely the shopper came back without
        // paying. Keep asking quietly in case the provider is only slow to report.
        setCardNotice(null);
      } else {
        // pending, paid or committing: nothing has been decided yet.
        setCardNotice(
          `Waiting for the card payment to be confirmed (${pending.paymentId}). If you did not pay, nothing was charged and you can carry on.`,
        );
      }
    }
    const timer = window.setInterval(() => void recover(), 3000);
    void recover();
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [cardAvailable, onPlaced, sessionId]);

  async function payByCard() {
    setPlacing("card");
    setResult(null);
    const { status, body } = await startCardCheckout(shipping);
    if (status === 200 && body?.checkout_url && sessionId) {
      const destination = safeCheckoutUrl(body.checkout_url);
      if (!destination) {
        setPlacing(null);
        setResult({
          ok: false,
          message: "The payment page address was not valid, so it was not opened. Nothing was charged.",
        });
        return;
      }
      sessionStorage.setItem(
        CARD_PENDING_KEY,
        JSON.stringify({ paymentId: body.payment_id, sessionId }),
      );
      onLeave(destination);
      return;
    }
    setPlacing(null);
    setResult({
      ok: false,
      message: errorMessage(body, "The card payment could not be started. Try again."),
    });
  }

  async function placeOrder() {
    setPlacing("direct");
    setResult(null);
    const { status, body } = await checkout();
    setPlacing(null);
    if (status === 200 && body?.order_number) {
      setResult({
        ok: true,
        orderNumber: body.order_number,
        sealed: body.receipt?.sealed ?? false,
        receiptId: body.receipt?.receipt_id ?? null,
      });
      onPlaced?.();
      return;
    }
    const message =
      (body as { detail?: { error_message?: string } } | null)?.detail?.error_message ??
      "The order could not be placed. Check that the bag has items and try again.";
    setResult({ ok: false, message });
  }

  function errorMessage(body: unknown, fallback: string): string {
    if (!body || typeof body !== "object") return fallback;
    const detail = (body as { detail?: unknown }).detail;
    if (typeof detail === "string") return detail;
    if (detail && typeof detail === "object") {
      const message = (detail as { error_message?: unknown }).error_message;
      if (typeof message === "string") return message;
    }
    return fallback;
  }

  async function payWithStablecoin() {
    setPlacing("stablecoin");
    setResult(null);
    try {
      const account = await connectWallet();
      const quote = await quoteStablecoin(shipping, account);
      if (quote.status !== 402 || !quote.body?.paymentId) {
        throw new Error(errorMessage(quote.body, "The store could not create a payment quote."));
      }
      if (!sessionId) throw new Error("The shopping session is not ready.");
      sessionStorage.setItem(
        "icommerce.pendingStablecoinPayment",
        JSON.stringify({ paymentId: quote.body.paymentId, sessionId }),
      );
      const paymentSignature = await signStablecoinPayment(quote.body, account);
      const settled = await settleStablecoin(
        quote.body.paymentId,
        quote.body.quoteDigest,
        paymentSignature,
      );
      if (settled.status === 202) {
        throw new Error(
          `Payment ${quote.body.paymentId} needs merchant reconciliation. Do not pay again.`,
        );
      }
      if (settled.status !== 200 || settled.body?.state !== "completed" || !settled.body.order_number) {
        throw new Error(errorMessage(settled.body, "The payment could not be completed."));
      }
      setResult({
        ok: true,
        orderNumber: settled.body.order_number,
        sealed: settled.body.receipt?.sealed ?? false,
        receiptId: settled.body.receipt?.receipt_id ?? null,
        transaction: settled.body.transaction_hash,
      });
      sessionStorage.removeItem("icommerce.pendingStablecoinPayment");
      setShowStablecoin(false);
      onPlaced?.();
    } catch (error) {
      setResult({
        ok: false,
        message: error instanceof Error ? error.message : "The stablecoin payment failed.",
      });
    } finally {
      setPlacing(null);
    }
  }

  const shippingComplete = Boolean(
    shipping.first_name &&
      shipping.last_name &&
      shipping.line1 &&
      shipping.city &&
      shipping.state &&
      shipping.postal_code &&
      /^[A-Z]{2}$/.test(shipping.country),
  );

  const addressFields = (
    <>
      <strong>Shipping address</strong>
      <div className="stablecoin-grid">
        {([
          ["first_name", "First name"],
          ["last_name", "Last name"],
          ["line1", "Address"],
          ["city", "City"],
          ["state", "State / province"],
          ["postal_code", "Postal code"],
          ["country", "Country code"],
        ] as const).map(([field, label]) => (
          <label key={field} className={field === "line1" ? "wide" : undefined}>
            <span>{label}</span>
            <input
              value={shipping[field] ?? ""}
              maxLength={field === "country" ? 2 : 200}
              autoComplete={field.replace("_", "-")}
              onChange={(event) =>
                setShipping((current) => ({
                  ...current,
                  [field]: field === "country"
                    ? event.target.value.toUpperCase()
                    : event.target.value,
                }))
              }
            />
          </label>
        ))}
      </div>
    </>
  );

  return (
    <div className="cart-block">
      <div className="cart-header">
        <h2>Your bag</h2>
        <span className="cart-count">{count} item{count === 1 ? "" : "s"}</span>
      </div>
      {items.length === 0 ? (
        <div className="cart-empty">
          Nothing in your bag yet.
          <br />
          Ask the assistant for something, or add a product it shows you.
        </div>
      ) : (
        <div className="cart-items">
          {items.map((item) => {
            const lineTotal = displayAmount(item.total_exact ?? item.line_total ?? null, currency);
            return (
              <div className="cart-item" key={item.product_id}>
                <div>
                  <div className="title">{item.title}</div>
                  <div className="meta">Qty {item.quantity}</div>
                </div>
                <div>{lineTotal ?? "—"}</div>
              </div>
            );
          })}
        </div>
      )}
      <div className="cart-footer">
        {subtotal !== null ? (
          <div className="subtotal-row">
            <span>Subtotal</span>
            <span>{subtotal}</span>
          </div>
        ) : null}
        {stablecoinAvailable ? (
          <button
            type="button"
            className="place-order-btn"
            disabled={items.length === 0 || placing !== null || busy}
            onClick={() => {
              setShowStablecoin((shown) => !shown);
              setShowCard(false);
            }}
          >
            Pay with USDC
          </button>
        ) : null}
        {showStablecoin ? (
          <div className="stablecoin-form">
            {addressFields}
            <button
              type="button"
              className="stablecoin-confirm"
              disabled={!shippingComplete || placing !== null || busy}
              onClick={payWithStablecoin}
            >
              {placing === "stablecoin" ? "Confirm in wallet..." : "Review and sign USDC payment"}
            </button>
            <p>
              Your wallet signs an exact, short-lived authorization. The store never receives
              your private key and will not retry an uncertain settlement.
            </p>
          </div>
        ) : null}
        {cardAvailable ? (
          <button
            type="button"
            className="place-order-btn"
            disabled={items.length === 0 || placing !== null || busy}
            onClick={() => {
              setShowCard((shown) => !shown);
              setShowStablecoin(false);
            }}
          >
            Pay by card
          </button>
        ) : null}
        {showCard ? (
          <div className="stablecoin-form">
            {addressFields}
            <button
              type="button"
              className="stablecoin-confirm"
              disabled={!shippingComplete || placing !== null || busy}
              onClick={payByCard}
            >
              {placing === "card" ? "Opening secure payment..." : "Continue to secure card payment"}
            </button>
            <p>
              You pay on the card provider&apos;s page; this store never sees your card number.
              The order is placed once the provider confirms the payment.
            </p>
          </div>
        ) : null}
        {directCheckoutAvailable ? (
          <button
            type="button"
            className="demo-order-btn"
            disabled={items.length === 0 || placing !== null || busy}
            onClick={placeOrder}
          >
            {placing === "direct" ? "Placing demo order..." : "Place demo order"}
          </button>
        ) : null}
        <p className="place-order-note">
          Only a trusted checkout action completes an order. The assistant can manage the bag,
          but it never signs or submits payment for you.
        </p>
        {cardNotice && !result?.ok ? <div className="order-result">{cardNotice}</div> : null}
        {result ? (
          result.ok ? (
            <div className="order-result success">
              <span className="order-number">Order {result.orderNumber}</span>
              {result.card ? (
                <span>Paid by card. The order was placed when the provider confirmed the payment.</span>
              ) : result.sealed ? (
                <span>Sealed kernel receipt {result.receiptId ?? "(unavailable)"} -- the engine vouched for this transaction.</span>
              ) : (
                <span>Receipt recorded, unsealed -- the kernel did not vouch for this write.</span>
              )}
              {result.transaction ? <span>On-chain transaction {result.transaction}</span> : null}
            </div>
          ) : (
            <div className="order-result error">{result.message}</div>
          )
        ) : null}
      </div>
    </div>
  );
}
