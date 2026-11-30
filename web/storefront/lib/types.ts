import type { KernelReceipt } from "icommerce-shared";

export type { Capabilities, KernelReceipt, StablecoinPayment } from "icommerce-shared";

export interface Product {
  product_id: string;
  title: string;
  brand?: string | null;
  price: number;
  currency?: string;
  rating?: number | null;
  review_count?: number | null;
  image_url?: string | null;
  category?: string | null;
  /** The engine's exact decimal price; display this, not `price`, when present. */
  price_exact?: string | null;
  /** False when no unit is available; absent in assistant replies that do not say. */
  in_stock?: boolean | null;
}

export interface ProductsPayload {
  title?: string;
  layout?: string;
  items: { product: Product; reason?: string }[];
}

export interface CartItem {
  product_id: string;
  title: string;
  price: number;
  quantity: number;
  image_url?: string | null;
  option_values?: Record<string, string>;
  /** The engine's exact decimal line total for this item (`POST /shopping/cart/add`).
   * Given by the host -- never recomputed here from `price * quantity`. */
  total_exact?: string | null;
  /** A `cart_update` chat event's own server-computed line total (vendor's
   * `cart_payload`); also given, not client arithmetic, but rounded rather than exact. */
  line_total?: number;
}

export interface CartPayload {
  items: CartItem[];
  currency: string;
  /** The engine's exact decimal subtotal, given by the host. */
  subtotal_exact?: string | null;
  grand_total_exact?: string | null;
  /** A `cart_update` chat event's own server-computed subtotal; given, not computed
   * here, but rounded rather than exact. */
  subtotal?: number;
}

export interface CheckoutResponse {
  order_number?: string;
  receipt: KernelReceipt;
}

export interface ShippingAddress {
  first_name: string;
  last_name: string;
  company?: string;
  line1: string;
  line2?: string;
  city: string;
  state: string;
  postal_code: string;
  country: string;
  phone?: string;
}

export interface PaymentRequirement {
  scheme: "exact";
  network: `eip155:${string}`;
  amount: string;
  asset: `0x${string}`;
  payTo: `0x${string}`;
  maxTimeoutSeconds: number;
  extra?: { name?: string; version?: string; quoteDigest?: string };
}

export interface StablecoinChallenge {
  x402Version: 2;
  resource: { url: string; description?: string; mimeType?: string };
  accepts: PaymentRequirement[];
  extensions?: Record<string, unknown>;
  paymentId: string;
  quoteDigest: string;
  expiresAt: string;
  detail?: unknown;
}

export interface OrderItem {
  product_id: string;
  title: string;
  quantity: number;
  price: number;
  option_values?: Record<string, string>;
  variant_of?: string | null;
}

export interface Order {
  order_id: string;
  status: string;
  placed_at: string;
  items: OrderItem[];
  total: number;
  currency?: string;
  estimated_delivery?: string | null;
  tracking_url?: string | null;
  /** The engine's own exact total for this order (`GET /shopping/orders`), read from
   * the matching engine order -- never recomputed from the `float` `total` above. */
  total_exact?: string | null;
  /** The engine's own human-facing order number, read from the matching engine order.
   * This is what the checkout response and the tour print -- `order_id` is the
   * engine's internal id, a different value a reader cannot match to it. */
  order_number?: string | null;
}

export interface OrdersPayload {
  orders: Order[];
}

/** A card payment as the shopper sees it. `checkout_url` is the provider's page. */
export interface CardPayment {
  payment_id: string;
  state:
    | "pending"
    | "paid"
    | "committing"
    | "completed"
    | "paid_unfulfilled"
    | "refunding"
    | "refunded"
    | "expired"
    | "failed";
  amount?: string;
  currency?: string;
  order_number?: string | null;
  checkout_url?: string | null;
}
