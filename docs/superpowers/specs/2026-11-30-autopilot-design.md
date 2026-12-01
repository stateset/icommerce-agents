# Autopilot: a brand that runs by itself, inside limits it wrote

Status: design, awaiting approval. Nothing here is built.

## Intent

Today the merchant agent acts only when a person chats with it, and every change it
proposes waits for a human operator to approve it in the portal. The owner wants a brand
to be able to run through this codebase without someone watching it.

The decision taken in conversation: **autopilot with a policy.** The agent runs on a
schedule with a standing brief, and a policy the brand writes approves and applies only
the changes inside its limits. Everything else waits for a person, exactly as today.
Money exceptions (payments with no order, refunds) stay with people.

## Goals

- The merchant agent can start work without a person: on an interval, and on demand.
- A change the agent staged during an autopilot run is approved and applied without a
  person **only** when the brand's policy allows that kind of change at that size.
- Every decision (applied, held, failed) is recorded with its reason and the policy
  that made it, and is visible to the operator.
- A person can pause the autopilot at once, and it stays paused across restarts.
- Off by default. A deployment with no policy file behaves exactly as it does today.

## Non-goals

- Refunds, payment reconciliation or any movement of money.
- Promotions and campaigns. A promotion writes a lasting price and nothing ends it
  (`docs/enforcement.md`), so it is never approved without a person in this version.
- Event triggers (a sale, a stock level). Interval and on-demand only.
- Auto-approving changes a person staged in chat. Those were proposed in a
  conversation with a person and are that person's to approve.
- A policy editor in the portal. The policy is a file the brand owns.

## Anti-goals

- The agent gaining any way to approve or apply its own change. The model never calls
  an approval; a deterministic policy check in the host does, after the agent's turn
  has ended.
- A second, weaker write path. Autopilot approval and apply go through the same
  `EngineMerchant.approve` and `apply_change` as an operator's, so the digest binding,
  single-use approval, stale-value refusal and the vendor guardrails all still apply.
- Limits looser than the built-in guardrails. A policy can only narrow them.

## Constraints

- `vendor/commerce-agents` is never edited.
- The control schema is forward-only; this adds version 4.
- No live model is available in this environment (the API key is rejected), so the
  agent step must be testable with a scripted model, and the policy step must be fully
  testable without any model.

## Approaches considered

1. **Scheduled proposals only.** The agent wakes by itself and stages proposals; a
   person approves each one. Lowest risk, but the brand is self-starting, not
   self-acting. Not chosen: it does not let the brand run unattended.
2. **Autopilot with a policy (chosen).** As above. The brand decides, in a file it
   owns, what the agent may do alone; the default is nothing.
3. **Full autonomy.** Everything inside the built-in guardrails (20% price, 50%
   promotion, 500-unit restock) is applied with no brand policy. Not chosen: those
   limits are generic, and a wrong decision becomes a live price with no person in
   the path.

The owner picked 2, and "people only" for money.

## Design

### The policy file

`ICOMMERCE_AUTOPILOT_FILE` names a JSON file, read at start-up and validated strictly
(unknown keys are an error, as with the store file). No variable, or `"enabled": false`,
means no autopilot.

```json
{
  "enabled": true,
  "brief": "Review stock and pricing. Restock anything under two weeks of cover.",
  "interval_minutes": 60,
  "daily_limit": 20,
  "rules": {
    "inventory_action": {"max_units": 100},
    "price_update": {"max_change_pct": 10, "allow_increase": false},
    "listing_update": {"fields": ["description", "image_url"]}
  }
}
```

- `rules` lists the kinds that may be approved without a person. A kind that is not
  listed is always held. `promotion` and `campaign` are rejected at load.
- `inventory_action.max_units`: the most units one item of a change may add. Two
  inventory actions are always held (builder's call, reviewer finding): a pause or
  reactivation, which is staged as an inventory action on the `status` field
  (`engine_backend/staging.py`), and a restock of a SKU that has no inventory item
  yet, because that goes through a kernel command whose sealed receipt names a
  person's delegation (`config/kernel-principal.json`).
- `price_update.max_change_pct`: the largest move on any item, in percent of the
  current price. `allow_increase` (default false) decides whether a rise qualifies.
- `listing_update.fields`: the only fields a change may touch, chosen from a fixed
  set validated at load: `description`, `image_url`, `category`, `brand`, `labels`.
  `unit_cost` and free-form attributes are never approved without a person
  (builder's call).
- `daily_limit`: the most changes applied by the autopilot in any 24 hours.
- `interval_minutes`: 0 means on demand only. Minimum 5 otherwise.
- A change with several items qualifies only if every item does.
- Limits above the guardrails actually enforced at apply (`EngineMerchant.config`)
  are rejected at load.
- `max_open_changes` (default 10): when this many autopilot-staged changes are still
  waiting for a person, the agent step is skipped, so held proposals cannot pile up
  run after run (builder's call).

### One run

1. **Guard.** Skip if paused, if no policy, or if a run is already in progress (one
   run at a time per host process; the existing merchant-operation and apply locks
   cover other processes).
2. **Agent step.** In a session of its own, bound to the autopilot principal, the
   merchant agent gets the brief as its message and runs one turn. It can read the
   store and stage changes; it has no approval, as now: the session never receives
   approved ids, so the agent's own `apply_change` keeps being refused. Its backend is
   wrapped so `discard_change` works only on changes the autopilot staged; without
   that the agent could discard a person's proposal (reviewer finding). A fresh
   session is used for each run. If no model is configured the step is skipped and
   the run says so.
3. **Policy step.** For each change still `staged` whose `created_by` is the
   autopilot principal: evaluate it against the policy.
   - Inside the policy and under the daily limit: approve as the autopilot principal,
     then apply through `EngineMerchant.apply_change`.
   - Otherwise: leave it staged for a person, and record why.
   - Leftovers from earlier runs (builder's calls): a change held as outside the
     policy is recorded once per policy version and not re-evaluated until the policy
     file changes; a change held only for the daily limit is evaluated again on the
     next run; a change whose apply failed is never retried by the autopilot.
4. **Record.** One row per decision: run id, change id, kind, decision
   (`applied`, `held`, `failed`), reason, policy digest, time.
5. **Stop on trouble.** If an apply ends needing reconciliation, or raises an
   unexpected error, the autopilot pauses itself with that reason and a person
   resumes it. An ordinary refusal before any write (a stale value, a change another
   process is already applying) is recorded as `failed` and does not pause it
   (reviewer finding: these are routine with more than one host process).

The autopilot principal is `service:autopilot`. It appears as `created_by` on what the
agent staged and `applied_by` on what the policy applied, so the existing audit trail
shows which changes no person approved.

### Surfaces

- `GET /merchant/autopilot` — state (off, running, paused and why), the policy in
  force, the last run, recent decisions.
- `POST /merchant/autopilot/run` — run once now.
- `POST /merchant/autopilot/pause` and `/resume`.
- In JWT mode the three POST routes need role `merchant_admin` or scope
  `autopilot:manage`: the same either-or check `payments:refund` uses
  (`Identity.permits`). Demo mode allows them.
- A background task in the host's lifespan runs on `interval_minutes`.
- Portal: a small panel with the state, a pause/resume button, "run now", and the
  recent decisions with their reasons. Held changes already appear in the existing
  approval queue.
- Metrics: a counter per decision.

### Stored data (control schema 4)

- `icommerce_autopilot_decisions(decision_id, store_id, run_id, change_id, kind, decision,
  reason, policy_digest, decided_at)`.
- `icommerce_autopilot_state(store_id PRIMARY KEY, paused, paused_reason,
  paused_by, updated_at, last_run_id, last_run_at, last_run_note)`.

### Testing

- Policy evaluation: pure function, table-driven tests for every rule and edge
  (multi-item, increase vs decrease, stock lowered, unlisted kind, status field).
- Policy file: strict loading, limits above guardrails refused, promotion refused.
- Run: with the agent step stubbed to stage known changes — in-policy applied through
  the real approve/apply path, out-of-policy left staged, a person's staged change
  untouched, daily limit, pause persisted, self-pause on failed apply, one run at a
  time.
- Agent step: with a scripted model, the brief reaches the agent and its staged
  change carries the autopilot principal.
- Routes: authorisation in JWT mode; off when no policy.
- Portal panel: component tests.
- Docs: `docs/autopilot.md`, an `examples/autopilot.example.json`, README and
  `docs/enforcement.md` updated to say plainly that with a policy in place some
  changes are applied without a person.

## Left to the builder

- Module layout (`engine_backend/autopilot.py` for policy and ledger, a host route
  module, a small runner).
- Exact wording of reasons and the portal panel's layout, following the existing
  payments panels.
- How the scripted model is wired for the agent-step test, following
  `tests/test_smoke_chat.py`.

## Known limits to state in the docs

- The agent step has not run against a live model here.
- With several host processes each runs its own interval; the apply locks prevent a
  double apply, but the brief may run more than once per interval.
