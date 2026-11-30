# Enforcement

Upstream `commerce-agents`' `require_host_approval` and the StateSet iCommerce engine's
kernel policy's `requires_approval: true` are the same rule, enforced twice, by two
different layers that do not trust each other: the agent layer (`merchant_agent.gates`,
run before a tool's backend call) and the engine's own kernel (`Commerce.execute_kernel_command`,
checked against `config/kernel-policy.json` before any domain logic runs). The kernel's
copy holds even when the agent layer is bypassed entirely — a client that skips the
tool-call confirmation, a direct call into `engine_backend`, a bug in this repo's own
gates — because the engine checks its own policy on every governed command, not because
it trusts the caller to have checked first. `scripts/denials.py` demonstrates all three
failure points this buys: two refusals the agent layer alone produces, and one the
engine produces from inside its own transaction after the agent layer's approval check
has already passed.

## The finding: the engine governs the transaction spine, not merchandising

The engine governs 26 of its 474 mutations across its full command surface, and
those 26 are the transaction spine — checkout, payments, refunds, returns, order and
reservation transitions, and the inventory ledger. That is a fact about the engine,
independent of any one deployment of it.

Named in the engine's own mutation boundary and reproduced in this repo's design
record: `checkout.commit`, `payments.create`, `payments.create_refund`,
`returns.transition`, `orders.transition`, `orders.ship`, `inventory.item.create`,
`inventory.reserve`, `inventory.reservation.confirm`, `inventory.reservation.release`,
`products.create`, `ledger.post`, the composite checkout entry, and the A2A escrow and
x402 settlement commands. That enumeration is the transaction spine rather than a
complete roster — the remainder of the 26 are further commands of the same kinds — and
the point of it holds either way: not one governed command touches a listing's price,
status, description, imagery, promotion, or campaign.

This deployment enables five of those 26 in its own kernel policy
(`config/kernel-policy.json`): `inventory.item.create`, `checkout.commit`,
`payments.create`, `payments.create_refund`, `products.create`. That is a fact about
this repo, and it is a materially smaller claim than the engine's own figure — the
other 21 governed commands, including every return and reservation command, are not
wired into this policy at all. This repo also implements neither a return flow nor a
reservation flow anywhere in `engine_backend/`, so "the engine governs returns and
reservation transitions" is a true statement about the engine and a false one about
this deployment: those particular governed commands exist in the engine, are not in
this policy, and have no code path here that would reach them regardless.

Of the five commands this deployment does enable, only one of the seven
`MerchantBackend` write paths (`apply_change`'s `ChangeKind` dispatch) ever reaches one:
bringing a brand-new SKU into the stock ledger (`inventory.item.create`, when a restock
names a SKU with no existing inventory item). Every other merchant write — repricing,
merchandising content, promotions, campaigns, and even restocking a SKU the store
already tracks — is a direct binding write (or, for three fields, direct SQL) plus an
activity-log entry, with no kernel receipt at all. It does not govern merchandising.

### Which of the five are reachable, and from where

`KernelClient.execute` is called from exactly three places in this repo:
`engine_backend/apply.py`, `host/`, and `scripts/denials.py`. Taking the five
enabled commands one at a time:

| Command | Issued from | Reachable in a running deployment? |
|---|---|---|
| `inventory.item.create` | `engine_backend/apply.py` (restock of a SKU with no inventory item) | **Yes** — an applied, approved staged change reaches it |
| `checkout.commit` | `host/shopping_routes.py`'s `POST /shopping/checkout` | **Yes** — a human click on the host route |
| `payments.create_refund` | `host/merchant_routes.py`'s `POST /merchant/payments/{id}/refund`, `scripts/denials.py`, `tests/test_kernel.py` | **Yes** — operator-initiated on the merchant portal and host route (no agent tool reaches it) |
| `payments.create` | `tests/test_kernel.py` | No — test only |
| `products.create` | nowhere | No — no code path issues it as a kernel command at all |

The bottom two are the honest part of this section. Nothing issues `payments.create`
outside `tests/test_kernel.py`, which uses it as the simplest governed command to assert
a sealed receipt against. And nothing issues `products.create` as a kernel command at all
— `engine_backend/seed.py` creates the seeded catalog through `commerce.products.create`
on the binding, which is an ungoverned write like every other binding call in this repo,
and does not pass through the policy. `payments.create_refund` is reachable only from the
operator's out-of-band HTTP route (`POST /merchant/payments/{id}/refund`) and the portal's
governed refund panel — never from a model tool call — with host-built operator approval
evidence.

So two of the five grants are policy with no code path behind them. They are kept in
`config/kernel-policy.json` because the policy file is this deployment's declared subset
of the engine's governed set, and the point this document exists to make is precisely the
gap between what the engine governs and what a chat turn can reach — a policy trimmed to
only the reachable commands would state the smaller claim by hiding the larger one. Do not
infer a payment-creation flow or a product-creation flow from their presence in the
policy: this repo shows those commands are governed, not that they are reachable.
`tests/test_kernel.py` fails if a command in the policy is not accounted for in this
table, so a grant added later cannot go undisclosed.

This means: **a merchant agent editing listings and prices is protected by its agent
layer alone.** There is no second, engine-side check on a price move, a status change,
or a promotion — the guardrails in `merchant_agent.changes` (the discount cap, the
provenance requirement, the approval gate) are the only thing standing between a model
and a listing write. This is exactly the case where upstream's staged-change-plus-
approval design is load-bearing rather than decorative: remove it, and nothing else in
this stack stops an unreviewed merchandising write.

## One row per write

| Write | Agent-layer gate | Engine-layer command | Evidence |
|---|---|---|---|
| Add to cart | `check_provenance`, `check_options` (`shopping_agent.gates`) | none | cart state only |
| Update/remove cart item | `check_provenance` (via `_check_provenance_or_cart`) | none | cart state only |
| Checkout (complete an order) | no agent tool reaches this route — `POST /shopping/checkout` is a human-clicked host route, not a tool | `checkout.commit` | sealed kernel receipt (`receipt_id`) |
| Stage a price update | `check_listing_provenance`, `check_listing_record_read`, guardrail discount cap (`merchant_agent.changes.check_guardrails`) | none (staging only; no live write) | `StagedChange` record |
| Stage a listing/promotion/campaign/inventory action | same staging gates as above, per kind | none (staging only) | `StagedChange` record |
| Apply a price update | `check_apply_change` (provenance, guardrails, `APPROVAL_GATE` when `require_host_approval`) + `EngineMerchant.apply_change`'s own `approved_ids` check | none — direct SQL `UPDATE product_variants` | activity-log id |
| Apply an inventory action — restock, SKU has an inventory item | same as above | none — `commerce.inventory.adjust` (not in the governed set) | activity-log id |
| Apply an inventory action — restock, SKU has **no** inventory item | same as above | `inventory.item.create` | **sealed kernel receipt** |
| Apply an inventory action — pause/activate | same as above | none — direct SQL `UPDATE products SET status` | activity-log id |
| Apply a listing content update | same as above | none — `write_merchandising` custom object; direct SQL for `description` | activity-log id |
| Apply a promotion | same as above | none — direct SQL price update(s) + `promotion` custom object | activity-log id |
| Apply a campaign | same as above | none — `campaign` custom object | activity-log id |
| Refund | no agent tool issues one — `POST /merchant/payments/{id}/refund` is an operator-clicked host route that builds the approval evidence from the session's operator | `payments.create_refund` (`requires_approval: true` in policy) | sealed kernel receipt, or an `agent-layer: blocked` outcome if attempted without approval evidence |

A "sealed kernel receipt" means `Receipt.sealed is True` and `Receipt.status ==
"succeeded"` — parsed from the engine's own JSON, not synthesized locally
(`engine_backend/kernel.py`). An "activity-log id" is an entry from
`commerce.activity_logs.record`, proving the write happened and who did it, but proving
nothing about whether the engine itself checked it — because for these writes, it did
not. A `blocked` outcome is `ToolOutcome.blocked` naming the gate that held the call;
the engine is never reached.

## Two things the binding does not expose, and why the workaround is sound

The installed `stateset-embedded` binding (1.28.5) exposes no mutator for variant
price, product status, or product description — no `products.update`, no variant-price
setter. `engine_backend/apply.py`'s dispatch functions write these three fields with
direct parameterized SQL, through `EngineStore.write_sql`, against the store's own
SQLite file instead. This was checked against the schema and its triggers directly, not
assumed: `PRAGMA table_info` shows neither `products` nor `product_variants` has a
trigger that maintains `updated_at` or `version`, so setting both by hand (as those
writes do) is complete — there is nothing else on either table
for a raw `UPDATE` to miss. `products`' `product_fts_{ai,ad,au}` triggers, which keep its
full-text search index in sync, are schema-level rather than connection-level, so they
fire identically for a write from this module's own connection as for one from the
engine's own handle. See `docs/mapping.md` for the full write-fallback list.

Reaching the row correctly is only half of sound, and the other half is not free. Two
SQLite libraries are open on that file — the engine's and Python's — and a direct-SQL
write is visible to the engine's handle only because `EngineStore._pin_connection` holds
a share of the WAL index for the store's lifetime. Without that, the write lands on disk
and the handle serving the storefront never sees it, silently and for the rest of the
process's life; and the pin holds that share only because it reads a table, not merely
because it opens a connection. `docs/mapping.md` has the mechanism, the measurements, and
why the symptom appears on some Python SQLite builds and not others. Anything that
weakens the pin makes this workaround unsound again, whatever the schema says.

## What `apply_change` holds on its own

Everything but one row of the table above is ungoverned, so for those writes
`EngineMerchant.apply_change` is the last check there is. Four things it refuses,
whichever path reached it (`tests/test_apply_integrity.py`):

- **A stale change.** A staged price or status change records the value it expected to
  replace, and the guardrails measure a price move from that recorded value. If the live
  value has moved since, the apply is refused and the change has to be staged again —
  otherwise two approved changes, each inside the 20% cap from 219.00, apply in sequence
  as a 43.9% jump.
- **A second write.** An apply is several writes — the live state, an activity-log
  entry, the change's own `APPLIED` status — with no engine transaction across them.
  `apply_started_at` is written to the change before the first one and removed only by
  the save that records the apply as done. A change still carrying it is refused, so an
  apply interrupted after its live write is left visibly unfinished rather than
  restocked twice. An apply that failed *before* writing anything (`ApplyContext.live_writes
  == 0`) has the mark cleared and can simply be retried.
- **A concurrent apply or discard.** Both run under `EngineStore.exclusive`, an advisory
  `flock` on `<db>.lock` on top of the in-process lock, so the host, an MCP server and a
  second host on one store file cannot both act on the same change. (POSIX only; on a
  platform without `fcntl` it falls back to the in-process lock.)
- **An approval that does not cover what is written.** The approval's digest covers the
  change's kind, its items, and the promotion or campaign draft stored beside it — a
  campaign apply writes the draft, not the items. An approval with no digest approves
  nothing, and a change id that does not exist cannot be approved.

## What the host does not do

- **Authenticate, unless asked to.** Session binding keeps identity out of the model's
  reach: it is never a tool argument or a request field. It is not a login. By default
  `POST /merchant/session` gives the operator binding to any caller that can reach the
  port, and that session can approve, apply and issue refunds. The engine still caps a
  refund at what was captured; nothing caps who asks. Two things narrow that
  (`tests/test_host_auth.py`): `scripts/run_demo.py` listens on `127.0.0.1` unless
  given `--host`, and a host started with `MERCHANT_OPERATOR_TOKEN` set refuses
  `POST /merchant/session` without `Authorization: Bearer <token>`. `GET /capabilities`
  reports which mode is in force (`operator_auth: open | required`) and the portal
  asks for the token when it is required. That is one shared secret for one operator
  identity — enough to stop an anonymous caller, not a user system: there are no
  per-operator accounts, the token does not expire, and it travels in clear unless TLS
  is in front. Shopping sessions are never authenticated; every one binds to the same
  seeded customer.
- **Keep a session forever.** A session idle for 12 hours is dropped, along with its
  cart mapping and chat transcript, and its id answers 401 from then on
  (`tests/test_session_expiry.py`). Nothing about a session survives a host restart
  either: bindings live in process memory by design.
- **Reserve stock.** `checkout.commit` does not look at the stock ledger and this repo
  drives no reservation flow (above). `POST /shopping/checkout` therefore checks each
  cart line against `inventory.get_stock` and answers 409 `cart.insufficient_stock`
  rather than commit an order for more than the store holds. The commit is what
  allocates the stock, so the check and the commit run as one step under
  `EngineStore.exclusive`: two carts racing for the last units cannot both complete,
  on one host or across two on the same store file. It is still not a reservation —
  nothing is held for a cart before checkout, so stock can be gone by the time a
  shopper clicks. A SKU with no inventory item at all is untracked and is not checked.

## The MCP path's approval is weaker than the HTTP host's

`docs/mcp.md` covers this in full; it is not restated here beyond the one sentence that
matters for this document's claim. The FastAPI host's `POST /merchant/changes/{id}/approve`
is a route only the operator's own browser session can reach — out-of-band by
construction, with the operator identity read from the session binding, never a request
body field. The MCP path's `host_approve` tool has no such separation: it is an ordinary
tool call, so its guarantee rests entirely on the connecting client prompting a human
before invoking it, and a client configured to auto-approve tool calls removes that
guarantee outright, with nothing in this process able to detect or refuse it. The two
paths are not equivalent, and the engine's own policy check on `payments.create_refund`
is what still holds regardless of which one an operator used to reach it.
