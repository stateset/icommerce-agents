"use client";

import { useState } from "react";
import type { ProductsPayload } from "../../lib/types";
import { addToCart } from "../../lib/api";

/** Formats an amount the host gave us; the exact decimal string wins over the float. */
function money(value: number | string, currency = "USD"): string {
  return new Intl.NumberFormat("en-US", { style: "currency", currency }).format(Number(value));
}

export function ProductCards({
  payload,
  onAdded,
}: {
  payload: ProductsPayload;
  onAdded: (cart: unknown) => void;
}) {
  const items = payload.items ?? [];
  const [adding, setAdding] = useState<string | null>(null);
  const [failed, setFailed] = useState<string | null>(null);
  if (!items.length) return null;
  return (
    <div>
      {payload.title ? <p style={{ fontSize: 13, fontWeight: 600, marginBottom: 6 }}>{payload.title}</p> : null}
      <div className="product-grid">
        {items.map(({ product, reason }) => (
          <div className="product-card" key={product.product_id}>
            <div className="thumb">{product.image_url ? null : "No image"}</div>
            <div className="title">{product.title}</div>
            <div className="price">{money(product.price_exact ?? product.price, product.currency)}</div>
            {reason ? <div className="reason">{reason}</div> : null}
            <button
              type="button"
              disabled={product.in_stock === false || adding !== null}
              onClick={async () => {
                setAdding(product.product_id);
                setFailed(null);
                const cart = await addToCart(product.product_id, 1);
                setAdding(null);
                if (cart) onAdded(cart);
                else setFailed(product.product_id);
              }}
            >
              {product.in_stock === false
                ? "Sold out"
                : adding === product.product_id
                  ? "Adding..."
                  : "Add to bag"}
            </button>
            {failed === product.product_id ? (
              <div className="reason" role="alert">
                This could not be added to your bag. It may have just sold out.
              </div>
            ) : null}
          </div>
        ))}
      </div>
    </div>
  );
}
