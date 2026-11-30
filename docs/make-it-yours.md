# Make it yours

The reference ships as a fictional store, ACME Supply. This page is how to run it as
your own: your products, stock, policies and name, with the same two agents and the same
enforcement. `examples/store.example.json` is a complete store file for a coffee
roaster; copy it and edit.

## 1. Describe your store in one file

```json
{
  "brand_name": "Juniper Coffee Roasters",
  "products": [
    {
      "name": "Ethiopia Guji Natural",
      "description": "A fruit-forward single-origin coffee, roasted light.",
      "variants": [
        { "sku": "GUJI-250G", "name": "250 g", "price": "18.50", "stock": 40 }
      ],
      "merch": { "brand": "Juniper", "category": "coffee", "unit_cost": 9.25 }
    }
  ],
  "policies": [
    { "policy_id": "returns", "title": "Returns", "body": "Unopened coffee can be returned within 14 days." }
  ],
  "customers": [
    { "email": "sam@example.invalid", "first_name": "Sam", "last_name": "Okafor" }
  ]
}
```

| Field | Required | What it becomes |
|---|---|---|
| `brand_name` | no (default `ACME Supply`) | The name both agents speak for, the merchant agent's store name, the heading and tab title of both web apps, and what the MCP servers call the store |
| `products[].name`, `description` | name | A product in the engine catalog |
| `products[].variants[]` | at least one | A purchasable SKU: `sku` (unique in the file), `name`, `price` (a decimal string, two places at most), `stock` (whole units, default 0) |
| `products[].merch` | no | Everything the shopping agent shows beyond name and price: `brand`, `category`, `rating`, `review_count`, `review_highlights`, `attributes`, `specs`, `long_description`, `unit_cost`, `option_names`, `variant_options`, `labels`, `image_url` |
| `policies[]` | no | What the shopping agent's `search_policies` tool reads: `policy_id`, `title`, `body`, optional `category` |
| `customers[]` | no | Customers in the engine: `email`, `first_name`, `last_name` |

Prices are strings so that `"18.50"` is exactly 18.50. `unit_cost` is what the merchant
agent's margin figures are computed from; leave it out and those figures are absent, not
zero. Text in `review_highlights` is third-party content: it reaches the model fenced as
quoted material, never as instructions.

The file is validated before a database is opened. An unknown field, a repeated SKU, a
negative price or stock, or a product with no variant stops the host with the file's
path and the reason.

## 2. Start it

```bash
export ICOMMERCE_STORE_FILE=/path/to/store.json
python scripts/run_demo.py --web --db data/my-store.db
```

Use a database path that does not exist yet: **the file seeds a new database and is not
applied to one that already has products.** That is deliberate. Once a store is live,
prices, descriptions and stock change through the merchant agent's staged changes and an
operator's approval, not by re-reading a file. To start again from an edited file,
point `--db` at a new path.

`--tour` is skipped with a store file, because the tour is scripted against ACME's SKUs.
The MCP servers read the same variable, so `STOREFRONT_MCP_DB` / `MERCHANT_MCP_DB`
pointed at a new path seed from the same file.

With Docker, put the file in the checkout before building, and set
`ICOMMERCE_STORE_FILE=/app/<its path in the repo>` in `.env`. Remove the old volume
first (`docker compose down -v`) so the store is seeded fresh.

## 3. Check it

```bash
curl -s localhost:8000/capabilities        # "brand_name" is yours
```

Open the storefront, add one of your SKUs to the bag and check out. A SKU with
`"stock": 0` is refused at checkout with `cart.insufficient_stock`. Open the portal and
ask the merchant agent for a listing, or stage a price change and approve it.

## What the file does not change

- **Who can sign in.** Demo mode signs every visitor in as one seeded shopper
  (`rowan@example.invalid`, created in every store) and one operator. Real identities
  come from JWT mode; see "Production configuration" in the README.
- **How an order is paid for.** Direct checkout is demo-only. A deployment with real
  authentication completes orders through stablecoin checkout
  (`docs/stablecoin-checkout.md`), card checkout (`docs/card-checkout.md`) or a payment
  rail you add in front of `HostContext.commit_cart`.
- **The agents' voice and rules.** `engine_backend/agent_config.py` holds the brand
  voice for each agent; the prompts, tools and gates come from the vendored
  `commerce-agents` packages and are not edited here.
- **Product disclosures.** ACME's per-product materials and origin facts are part of its
  seed, not of the store file; a custom store has none until you add them in
  `engine_backend/content.py`.
- **The MCP server names.** The servers still register as `acme-storefront` and
  `acme-merchant-back-office`, because client configurations refer to them by name.
  What they tell a connecting client about themselves uses your brand. The browser tab
  titles follow your brand once the page has loaded; the static title in
  `web/*/app/layout.tsx`, shown for a moment before that, is still ACME's.
- **The live evals.** `evals/` grades the agents against ACME's catalog and cannot grade
  a custom store.
