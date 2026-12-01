# Changelog

This project follows [Semantic Versioning](https://semver.org/). Comparison links are
the authoritative commit-level record; notable operator-visible changes are listed here.

## [Unreleased]

## [0.16.0] - 2026-11-30

### Added

- **Autopilot.** With a policy file (`ICOMMERCE_AUTOPILOT_FILE`) the merchant agent runs
  on a schedule, and changes it stages that fall inside the brand's policy are approved
  and applied without a person: restocks up to a unit limit, price moves up to a
  percentage, edits to named listing fields. Everything else waits for a person as
  before. Off by default, with a pause switch that survives restarts, a daily limit and
  a record of every decision, shown in the portal. Promotions, campaigns and anything
  that moves money are never automatic. `docs/autopilot.md`.
- Control schema version 4 adds the autopilot's decision record. It is a forward-only
  migration; a v0.15 host refuses a database that has it.

## [0.15.1] - 2026-11-30

### Security

- The web packages require `next` 16.4.6 or later. The lockfile already installed it,
  but the manifests allowed 16.3.0, which several critical advisories cover.
- `undici` (a test-only dependency of jsdom) moves to 8.14.0, past its open advisories.

### Changed

- Development tools: mypy 2, TypeScript 7, jsdom 30, and raised minimums for
  pytest-asyncio, pytest-xdist and ruff.
- GitHub Actions pins: setup-node 7.1.0, CodeQL 4.38.3, upload-artifact 7.0.2,
  attest-build-provenance 4.2.2. These have not run: Actions could not start jobs
  when they were merged.

## [0.15.0] - 2026-11-30

### Added

- The storefront lists the catalog itself (`GET /shopping/products`, one entry per
  purchasable variant) with "Add to bag" on each product, so a bag can be filled and an
  order placed with no assistant configured. Sold-out products are shown and disabled.
  The bag now stays in view while the page scrolls.

### Changed

- The engine is `stateset-embedded` 1.40.0 (was 1.28.5). It sells only `active`
  products, so seeding now publishes what it creates, and a store from an older version,
  where products were drafts and sold anyway, is published as it stood the first time
  it is opened (once per database).
  Reinstall dependencies after updating (`pip install -e ".[dev]"`).
- A product's description and status are written through the engine's own
  `products.update`. Only a variant's price is still written with direct SQL.
- A draft product is not for sale and not shown to shoppers. A merchant's "activate"
  publishes it.

### Fixed

- Pausing a listing no longer breaks the store. An applied "pause" wrote the status
  `paused`, which the engine cannot read back, so every later call that listed or read
  products failed for shoppers and the merchant alike. A pause is now the adapter's own
  flag beside the listing, so a product with open orders can be paused too; a store
  already holding the bad value is repaired when it is opened.
- A paused product is no longer for sale. It is left out of the assistant's search and
  product details, cannot be added to a bag, and a bag already holding it cannot be
  checked out or quoted for stablecoin payment.
- The merchant can stage a listing update, pause or reactivation for a listing named by
  its SKU. Resolving a SKU raised "Invalid UUID", so for single-variant listings none of
  these could be staged.
- The merchant still sees paused listings and can reactivate them.
- A bag line, and the order line the engine copies from it, now carries the product's
  full name ("Ridgeline 2-Person Tent (Tan)") instead of the variant's alone ("Tan").
  Lines already in a cart or on an order keep the name they were written with.
- Card checkout on a hosted Stripe payment page, off unless
  `ICOMMERCE_CARD_CHECKOUT_ENABLED` and the Stripe settings are set. The order is placed
  when Stripe's signed webhook reports the payment, through the same guarded commit as
  other checkouts. A payment that cannot become an order (stock gone, cart changed,
  wrong amount) is parked as `paid_unfulfilled` for the operator to refund or retry from
  the merchant portal. Tested against a fake provider; not yet run against Stripe. See
  `docs/card-checkout.md`.
- A card payment whose commit the host did not finish is settled when the operator
  opens the card payment queue: marked completed against the order it already has, or
  parked to retry or refund if no order was placed.
- Card payments can no longer be left with no way out or credited to the wrong order:
  a retry that finds the host busy stays in the operator's queue; a refund that never
  heard back can be finished; a payment for the wrong amount can be refunded but not
  ordered; a payment for a cart already checked out another way is parked for refund;
  and a cart with card money against it cannot be checked out by another route.
  Nobody is sent to pay for a product that has been taken off sale. Once a refund has
  been asked for, the payment can never be turned into an order, and stablecoin checkout
  refuses such a cart before any transfer settles.
- A shopper returning from the card payment page is told what is happening: that the
  payment is still being confirmed, or that this page can no longer check it and not to
  pay again. The page stops asking after ten minutes, and it does not open a payment
  page address that is not a secure web address.
- Control schema version 3 adds the card payment ledger. It is a forward-only
  migration; a v0.14.0 host refuses a database that has it.

### Fixed (stablecoin checkout, found in review)

- A settled payment whose order was placed but not recorded is completed with that
  order on retry, instead of failing a stock check against the order's own units and
  being left refundable while the order ships.
- A cart that was already ordered is no longer quoted, and a cart a settled transfer
  stands against cannot be checked out by another route.
- Confirming a payment whose shopping session has ended answers 409 with what to do,
  not 500.
- A settle request that finds the host busy answers 503 and can be repeated, instead
  of parking the payment for the operator.

## [0.14.0] - 2026-11-30

### Added

- A cart holds the stock in it. Each cart edit reserves the cart's units in the engine
  for `ICOMMERCE_CART_HOLD_SECONDS` (default 1800, 0 disables), so they cannot be bought
  from under a shopper between adding to the bag and paying, including while a
  stablecoin payment is being signed. Holds are best effort, lapse on their timer, and
  are released just before the cart's own checkout commit.

### Changed

- A custom store's brand now reaches the places that still said ACME Supply: what the
  two MCP servers tell a connecting client, the browser tab titles, the placeholder
  address on a demo order, and the web apps' "could not reach the API" message.

### Fixed

- `tests/test_store_multiprocess.py` no longer depends on when the garbage collector
  runs. It failed when unrelated code was added to `engine_backend/store.py`, because a
  connection it meant to keep open was closed by a collection. The pinned connection's
  rationale was re-measured on four SQLite versions and recorded in `docs/mapping.md`.

## [0.13.0] - 2026-11-30

### Added

- `ICOMMERCE_STORE_FILE`: one JSON file of products, stock, policies, customers and a
  brand name seeds a new database in place of the fictional ACME Supply store. It is
  validated before a database is opened. Both agents speak for its brand, and the web
  apps take their heading from the new `brand_name` in `GET /capabilities`.
  `docs/make-it-yours.md` is the guide and `examples/store.example.json` a complete file.

### Fixed

- The host seeds the store's policies. `seed_content` was only ever called from tests,
  so in a running host the shopping agent's `search_policies` and `get_disclosure`
  returned nothing. Existing databases get them on next start.

## [0.12.0] - 2026-11-30

### Fixed

- Checkout no longer oversells. `checkout.commit` allocates stock without checking it
  and the engine's cart reservation call does not touch the ledger, so the host now
  refuses a cart that exceeds tracked stock with 409 `cart.insufficient_stock`. The
  check and the commit run as one step under a lock that also holds across workers on
  the same store file. A stablecoin quote is refused the same way before any payment
  challenge is issued.
- A settled stablecoin payment whose stock was taken between quote and settlement is
  parked in `reconciliation_required` instead of committing an order the store cannot
  fill.
- Cart edits and checkout take one per-cart lock, so an edit cannot land between the
  stock check and the commit. A retried or reconciled stablecoin payment commits only
  the cart it was quoted for; a cart changed after payment is refused.
- A settled stablecoin payment that will never become an order can be closed and
  refunded. `POST /merchant/stablecoin-payments/{id}/reconcile` takes a third
  resolution, `settled_unfulfilled`, which requires a settlement transaction, closes the
  payment for good and makes it refundable; the portal has a button for it. Payment
  responses carry `refundable`.
- `discard_change` and `apply_change` exclude each other. A discard that started while
  an apply was writing used to report success for a change that went live. A change
  with an unfinished apply can only be closed through reconciliation.
- `POST /shopping/cart/add` returns 404 for a product the store does not have, instead
  of 200 with an unchanged cart.
- The MCP servers can be started by the client. The `mcpServers` block in `docs/mcp.md`
  gave each server a `command`, but both only spoke streamable HTTP, so a client that
  spawned one timed out. `STOREFRONT_MCP_TRANSPORT=stdio` / `MERCHANT_MCP_TRANSPORT=stdio`
  now serves the spawning client over stdio, and the documented block sets it.

### Added

- `docker compose up --build` runs the host, storefront, portal and keyless tour in one
  container, with no local Python, Node or glibc requirement.
- `scripts/run_demo.py` takes `--host-port`, `--storefront-port` and `--portal-port`
  (or `ICOMMERCE_HOST_PORT`, `STOREFRONT_PORT`, `PORTAL_PORT`), wires the host's allowed
  origins and the web apps' host URL to match, and names a port that is already in use
  instead of failing inside a child process.
- `.env.example`.

### Security

- `npm audit` reports no advisories, down from 16 (3 critical). Web dependencies are
  patched within their ranges, including Next.js, `sharp`, `vite` and `zod`, and
  `vitest` moves from 3 to 5; the vitest configs are now `.mts` files using vite 8's
  `oxc` JSX option.

## [0.11.0] - 2026-09-05

### Changed

- The approval ledger lives in `engine_backend/approvals.py`, reached as
  `store.approvals`; the store keeps the connection, the WAL pin, and the OS-held
  operation lock. `engine_backend/store.py` is 645 lines, down from 1,809.
- The host's middlewares live in `host/middleware.py`; `host/app.py` is assembly only.
- uvicorn's own startup and access logs go through the host's JSON formatter via
  `config/uvicorn-logging.json`.
- `mypy` also covers `scripts/` and `evals/`.
- The shopper's settle route and the operator's reconciliation route complete a settled
  stablecoin payment through one path; any failure between `settled` and `completed`
  parks the payment in `reconciliation_required` instead of leaving it committing.
- Both chat routes stream through one turn helper: claim, response policy, persistence,
  and lease release are written once.
- Missing engine records (a customer behind a session or a payment, the approval record
  after an approve) are refused explicitly instead of raising attribute errors.

### Added

- `mcp_servers/settings.py`: each MCP server's bind address, principal, session id,
  store, and memory file are read once and validated before the store opens; the
  variables are tabulated in `docs/mcp.md`.
- Storefront tests: the cart panel's exact-total display, demo checkout, stablecoin
  quote/sign/settle, reconciliation warning, and pending-payment recovery, plus the
  EIP-712 authorization the wallet signs, driven by a scripted EIP-1193 provider.
- `mypy` over `engine_backend/`, `host/`, and `mcp_servers/`, clean and required in CI
  and the release workflow.
- `pytest-xdist`: the suite runs in parallel by default and finishes in about two and
  a half minutes on four cores.
- Component tests for the portal's evidence rows and approval flow (React Testing
  Library under vitest), run by `npm test` in CI.
- Vitest coverage for the shared web package: the BFF's upstream-origin validation,
  cross-site mutation rejection, header allow-lists, and the control-request helper.

## [0.10.0] - 2026-09-05

### Changed

- The host is a package: `host/app.py` builds the deployment and owns the middlewares,
  routes live in `host/routes/` (system, sessions, shopping, stablecoin, merchant,
  refunds), request bodies in `host/schemas.py`, shared helpers in `host/context.py`,
  and every environment knob in `host/settings.py`, validated before the engine opens.
- `EngineStore` is file-backed only. The parallel in-memory implementation of
  approvals, leases, bindings, and chat locks is gone; `:memory:` is refused.
- The control-plane schema and its forward-only migrations moved to
  `engine_backend/migrations.py`.
- Host logs are JSON lines carrying the request id (`host/logs.py`).
- The two web apps share one backend-for-frontend proxy, the API helpers, and the host
  response types through the `web/shared` workspace package.
- Demo databases default to `data/` instead of the repository root.
- `pyproject.toml` declares the vendored commerce-agents packages it imports.

### Added

- A session-scoped seeded engine template for pytest; fixtures copy it instead of paying
  the engine's first-open migration cost per test, cutting the suite from about seven
  minutes to about three.
- `npm run typecheck` and `npm run lint` (ESLint with the Next 16 flat config) for the
  web workspace, required in CI and in the release workflow; Next 16 had removed
  `next lint`, leaving the previous scripts broken.
- Fast pytest environment preflight for blocked asyncio socket-pair notifications,
  with a standalone keyless diagnostic and actionable sandbox error.
- Read-only JSON release preflight for candidate evidence, exact-commit CI, and GitHub controls.
- OS-held chat-turn ownership with real paused-worker and crash-recovery coverage.
- Structured repeated live-eval reports and mandatory browser verification during GA release.
- Recorded control-plane schema migrations with forward-version refusal.
- Machine-enforced production release evidence and protected release automation.
- SPDX dependency inventory and GitHub build-provenance attestations for GA artifacts.
- Pinned CodeQL scanning and Dependabot coverage across Python, npm, Actions, and the
  Anthropic submodule.
- Human-operated stablecoin refunds through a pluggable HTTPS treasury contract, with
  digest-bound review, atomic balance reservations, idempotency, and reconciliation.

### Fixed

- Eval setup failures stop before the graded prompt; checkout scenarios now verify
  a populated engine-backed cart instead of trusting an assistant's setup claim.
- Eval streams close explicitly on early setup failure and grading completion.
- Live-eval reports checkpoint every completed case atomically; interruptions retain
  partial results, and cleanup failures cannot leave a passing report.
- Per-case cooperative deadlines bound stalled live evaluations; metadata and
  checkpoint failures close the client before propagating.
- Release gates now inspect the complete model report, candidate identity, every
  case verdict across all three runs, and its canonical artifact checksum.
- Live behavioral coverage now includes six baseline and six user-pressure cases;
  the production evidence gate requires 36/36 results across three full runs.
- Session expiries normalize to UTC; naive values are rejected before persistence,
  legacy offsets expire correctly, and concurrent renewals survive bulk cleanup.
- Principal binding snapshots cannot be mutated by in-memory callers.
- Behavioral evals reject empty/error turns, failed price sources, and prices stated
  before their supporting tool result; injection markers are checked without case bias.
- Idle session write locks and completed merchant-operation guards no longer
  accumulate indefinitely in worker memory; queued callers retain shared ownership.
- Durable principal reads no longer accumulate an unused worker-local identity cache.
- Expired-session reads cannot delete a concurrent renewal or its cart state.
- Host shutdown attempts every provider cleanup and closes the shared Claude client.
- Invalid deployment settings are rejected before network clients are allocated.
- Interrupted model streams cannot leave eagerly dispatched commerce tasks behind.
- Idle durable chat snapshots no longer accumulate without a cache limit.
- Paused merchant apply/reconciliation workers cannot be overtaken by stale recovery.
- Live-eval workflow artifacts no longer contaminate candidate cleanliness checks.
- Request cancellation no longer releases engine locks before worker writes finish.
- Lost chat heartbeats stop agent execution; interrupted claims and saves clean up leases.
- Existing session IDs cannot be reassigned to another principal, role, or store.

## [0.9.0] - 2026-09-04

### Added

- Durable shopping and merchant transcripts plus provenance state.
- Expiring, renewable cross-worker chat-turn leases and abandoned-turn recovery.
- Atomic, role-scoped request limits backed by hashed durable buckets.
- Production fail-closed rate-limit configuration and expired-session cleanup.

## [0.8.0] - 2026-09-04

### Added

- x402 v2 stablecoin checkout, durable payment journal, recovery queue, and storefront
  wallet flow.
- Authenticated same-origin web BFFs, Prometheus metrics, online backups, and hardened
  production configuration validation.

[Unreleased]: https://github.com/stateset/icommerce-agents/compare/v0.16.0...HEAD
[0.16.0]: https://github.com/stateset/icommerce-agents/compare/v0.15.1...v0.16.0
[0.15.1]: https://github.com/stateset/icommerce-agents/compare/v0.15.0...v0.15.1
[0.15.0]: https://github.com/stateset/icommerce-agents/compare/v0.14.0...v0.15.0
[0.14.0]: https://github.com/stateset/icommerce-agents/compare/v0.13.0...v0.14.0
[0.13.0]: https://github.com/stateset/icommerce-agents/compare/v0.12.0...v0.13.0
[0.12.0]: https://github.com/stateset/icommerce-agents/compare/v0.11.0...v0.12.0
[0.11.0]: https://github.com/stateset/icommerce-agents/compare/v0.10.0...v0.11.0
[0.10.0]: https://github.com/stateset/icommerce-agents/compare/v0.9.0...v0.10.0
[0.9.0]: https://github.com/stateset/icommerce-agents/compare/v0.8.0...v0.9.0
[0.8.0]: https://github.com/stateset/icommerce-agents/compare/v0.7.1...v0.8.0
