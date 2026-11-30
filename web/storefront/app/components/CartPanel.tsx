"use client";

import { useState } from "react";
import { checkout, removeCartItem, updateCartItem } from "../../lib/api";
import type { CartPayload, ShippingAddressInput } from "../../lib/types";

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
  onCartUpdated,
  onPlaced,
}: {
  cart: CartPayload | null;
  busy: boolean;
  onCartUpdated?: (next: CartPayload) => void;
  onPlaced?: () => void;
}) {
  const [placing, setPlacing] = useState(false);
  const [updatingSku, setUpdatingSku] = useState<string | null>(null);
  const [address, setAddress] = useState<ShippingAddressInput>({
    line1: "",
    city: "",
    state: "",
    postal_code: "",
    country: "US",
  });
  const [result, setResult] = useState<
    { ok: true; orderNumber: string; sealed: boolean; receiptId: string | null } | { ok: false; message: string } | null
  >(null);

  const items = cart?.items ?? [];
  const count = items.reduce((sum, item) => sum + item.quantity, 0);
  const currency = cart?.currency ?? "USD";
  const subtotal = displayAmount(cart?.subtotal_exact ?? cart?.subtotal ?? null, currency);

  async function adjustQuantity(productId: string, nextQty: number) {
    setUpdatingSku(productId);
    const next =
      nextQty <= 0 ? await removeCartItem(productId) : await updateCartItem(productId, nextQty);
    setUpdatingSku(null);
    if (next) onCartUpdated?.(next);
  }

  async function placeOrder() {
    setPlacing(true);
    setResult(null);
    const customAddress =
      address.line1.trim() && address.city.trim() && address.state.trim() && address.postal_code.trim()
        ? address
        : null;
    const { status, body } = await checkout(customAddress);
    setPlacing(false);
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

  return (
    <div className="cart-block">
      <div className="cart-header">
        <h2>Your bag</h2>
        <span className="cart-count">
          {count} item{count === 1 ? "" : "s"}
        </span>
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
            const itemBusy = updatingSku === item.product_id || placing || busy;
            return (
              <div className="cart-item" key={item.product_id}>
                <div>
                  <div className="title">{item.title}</div>
                  <div className="qty-controls">
                    <button
                      type="button"
                      className="qty-btn"
                      aria-label={`Decrease quantity for ${item.title}`}
                      disabled={itemBusy}
                      onClick={() => adjustQuantity(item.product_id, item.quantity - 1)}
                    >
                      -
                    </button>
                    <span className="meta">Qty {item.quantity}</span>
                    <button
                      type="button"
                      className="qty-btn"
                      aria-label={`Increase quantity for ${item.title}`}
                      disabled={itemBusy}
                      onClick={() => adjustQuantity(item.product_id, item.quantity + 1)}
                    >
                      +
                    </button>
                    <button
                      type="button"
                      className="remove-btn"
                      disabled={itemBusy}
                      onClick={() => adjustQuantity(item.product_id, 0)}
                    >
                      Remove
                    </button>
                  </div>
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
        {items.length > 0 ? (
          <details className="shipping-details">
            <summary>Shipping address (optional)</summary>
            <div className="shipping-fields">
              <input
                placeholder="Street address"
                value={address.line1}
                onChange={(e) => setAddress((prev) => ({ ...prev, line1: e.target.value }))}
              />
              <div className="shipping-row">
                <input
                  placeholder="City"
                  value={address.city}
                  onChange={(e) => setAddress((prev) => ({ ...prev, city: e.target.value }))}
                />
                <input
                  placeholder="State"
                  value={address.state}
                  onChange={(e) => setAddress((prev) => ({ ...prev, state: e.target.value }))}
                />
                <input
                  placeholder="ZIP"
                  value={address.postal_code}
                  onChange={(e) =>
                    setAddress((prev) => ({ ...prev, postal_code: e.target.value }))
                  }
                />
              </div>
            </div>
          </details>
        ) : null}
        <button
          type="button"
          className="place-order-btn"
          disabled={items.length === 0 || placing || busy}
          onClick={placeOrder}
        >
          {placing ? "Placing order..." : "Place order"}
        </button>
        <p className="place-order-note">
          This is the only action that completes an order. The assistant can add items and
          show you the bag, but it never checks out for you.
        </p>
        {result ? (
          result.ok ? (
            <div className="order-result success">
              <span className="order-number">Order {result.orderNumber}</span>
              {result.sealed ? (
                <span>
                  Sealed kernel receipt {result.receiptId ?? "(unavailable)"} -- the engine vouched
                  for this transaction.
                </span>
              ) : (
                <span>Receipt recorded, unsealed -- the kernel did not vouch for this write.</span>
              )}
            </div>
          ) : (
            <div className="order-result error">{result.message}</div>
          )
        ) : null}
      </div>
    </div>
  );
}
