# Card checkout

A shopper can pay by card on a hosted payment page (Stripe Checkout). It is off unless
you configure it. No card data reaches this host: the shopper pays on Stripe's page, and
the order is placed when Stripe's signed webhook reports the payment, through the same
guarded `checkout.commit` as every other checkout.

**Status.** The rail is exercised by `tests/test_card_checkout.py` against a fake
provider, and the Stripe client is checked against a mocked HTTP transport. It has not
been run against Stripe itself. Run the test-mode walkthrough below with your own test
keys before taking real payments.

## Turn it on

```bash
export ICOMMERCE_CARD_CHECKOUT_ENABLED=1
export STRIPE_SECRET_KEY=sk_test_...          # a secret or restricted key
export STRIPE_WEBHOOK_SECRET=whsec_...        # the signing secret of your webhook endpoint
export ICOMMERCE_CARD_SUCCESS_URL='http://localhost:3000/?paid={PAYMENT_ID}'
export ICOMMERCE_CARD_CANCEL_URL='http://localhost:3000/'
```

The host refuses to start if the rail is enabled and any of these is missing or
malformed. `{PAYMENT_ID}` in either URL is replaced with the payment's id.
`/capabilities` reports `card_checkout: available`, and the storefront shows
"Pay by card".

`STRIPE_API_BASE` points the client somewhere other than Stripe. It must be https, or
http on the same machine, and exists for testing against a stand-in such as
`stripe-mock`; the secret key is sent to whatever it names.

A restricted key needs write access to Checkout Sessions and Refunds, and nothing else.

In Stripe, add a webhook endpoint at `https://<your host>/webhooks/stripe` subscribed to
`checkout.session.completed`, `checkout.session.async_payment_succeeded` and
`checkout.session.expired`.

## Try it in test mode

```bash
stripe listen --forward-to localhost:8000/webhooks/stripe   # prints a whsec_... secret
python scripts/run_demo.py --web                             # with the variables above
```

Add something to the bag, choose "Pay by card", and pay with Stripe's test card
`4242 4242 4242 4242`. You are returned to the storefront, which shows the order once the
webhook has arrived.

## What happens

1. `POST /shopping/checkout/card` with a shipping address. The host checks stock,
   restarts the cart's stock hold, records the attempt with a digest of the cart, and
   asks Stripe for a Checkout Session for exactly the engine's grand total, as one line.
   It returns `checkout_url`. Nothing is ordered.
2. The shopper pays on Stripe's page.
3. Stripe calls `POST /webhooks/stripe`. The host verifies the signature over the raw
   body (HMAC-SHA256, five-minute tolerance), then checks that the amount and currency
   Stripe reports are the ones recorded in step 1.
4. The host commits the cart, with the stock check and the paid-cart check under the
   same locks as any checkout, and marks the payment `completed` with its order number.
5. The storefront polls `GET /shopping/checkout/card/{payment_id}` and shows the order.

Starting again for an unchanged cart returns the same payment page. A changed cart gets
a new payment and the old one is closed.

## When money cannot become an order

A payment ends up `paid_unfulfilled`, with the reason recorded, when Stripe reports it
paid and the order cannot be placed:

- the stock was bought by someone else after the cart's hold lapsed;
- the cart was changed after the shopper left to pay;
- the amount or currency Stripe reports is not what was recorded;
- the shopper's session, or the customer, no longer exists.

Nothing is ordered and nothing is oversold. The shopper is told the payment was received
and not to pay again. The operator sees it in the merchant portal under "Card payments
without an order", and through `GET /merchant/card-payments`, and can:

- **Refund in full**: `POST /merchant/card-payments/{payment_id}/refund`. Needs the
  `payments:refund` scope outside demo mode. The same idempotency key is sent on every
  attempt, so a retry after a lost response cannot refund twice.
- **Retry the order**: `POST /merchant/card-payments/{payment_id}/retry`, once the cause
  is fixed (stock is back). Needs `payments:reconcile`. The cart must still be the one
  that was paid for.

If the host is too busy to commit when the webhook arrives, it answers 503 and the
payment stays `paid`, so Stripe delivers the event again.

## States

| State | Meaning |
|---|---|
| `pending` | Payment page created; not paid |
| `paid` | Stripe reported it paid; commit not yet done |
| `committing` | The order is being placed |
| `completed` | Order placed; `order_number` is set |
| `paid_unfulfilled` | Money received, no order; refund or retry. A payment for the wrong amount or currency can only be refunded, and the refund returns whatever was actually taken |
| `refunding` / `refunded` | Refund in progress / returned in full. A refund whose outcome is unknown (no answer, a 5xx, an error page) stays `refunding`; after two minutes it can be asked for again (same idempotency key). Once a refund has been asked for, the payment can never be ordered, even if Stripe refused it |
| `expired` | The page expired, or the cart changed and a new payment replaced it |
| `failed` | Stripe refused to create the payment page |

Every transition is appended to `icommerce_card_payment_events`.
`icommerce_card_payments_total{action,outcome}` in `/metrics` counts starts, webhooks,
refunds and retries.

## Limits

- **Not run against Stripe.** See Status above.
- **Completed orders are not refunded here.** This rail refunds only money with no order
  behind it. Refunding a placed order is a returns decision; do it in Stripe and record
  it in your own process.
- **A payment left in `committing`** by a host that stopped mid-commit is settled the
  next time the operator opens the card payment queue, once it is two minutes old. If
  the cart was checked out, the payment is marked `completed` against the order it
  already has (the commit is idempotent per cart, so nothing is placed twice);
  otherwise it is parked as `paid_unfulfilled` to retry or refund. Nothing does this on
  a timer, so it waits until someone looks.
- **A refund Stripe will not make leaves the payment parked.** A disputed charge, for
  example. It can be refunded again (each attempt after a refusal is a new request, for
  whatever is left), but it can no longer be ordered, and its cart stays closed to
  every checkout route. If the money was returned in Stripe's dashboard, asking again
  here records it once Stripe answers that the charge is already refunded. There is no
  "close" action for money settled entirely outside this system.
- **A payment still `paid` after an hour** (the host was too busy when Stripe reported
  it, and Stripe stopped retrying) is parked the same way, when the operator looks.
- **A cart with card money against it can only be ordered for that payment.** Until the
  payment ends in an order or a refund, direct and stablecoin checkout refuse the cart
  (`cart.payment_in_progress`). A payment that arrives for a cart already checked out
  another way is parked for refund, never credited to that order.
- **The hold is 30 minutes by default and Stripe's page lasts 31.** A shopper who pays
  in the last minute can lose the stock to someone else; that payment is parked, not
  oversold.
- **Two-decimal currencies only.** Zero- and three-decimal currencies are refused when
  the payment is started.
- **One line item.** Stripe sees the order total, not the individual products, so that
  tax, shipping and discounts are never recomputed outside the engine.
- **Tax, fraud screening, disputes and receipts** are your Stripe account's settings and
  your responsibility.
