# Autopilot: a brand that runs by itself, inside limits it wrote

Without an autopilot the merchant agent acts only when a person chats with it, and every
change it proposes waits for a person to approve it. With one, the agent also runs on a
schedule, and a policy **you** write decides which of its proposals are applied without
anyone approving them. Everything outside that policy still waits for a person.

It is off unless you turn it on.

## Turn it on

Write a policy file and point `ICOMMERCE_AUTOPILOT_FILE` at it before starting the host:

```bash
ICOMMERCE_AUTOPILOT_FILE=examples/autopilot.example.json python scripts/run_demo.py --web
```

```json
{
  "enabled": true,
  "brief": "Review stock and pricing. Restock anything under two weeks of cover.",
  "interval_minutes": 60,
  "daily_limit": 20,
  "max_open_changes": 10,
  "rules": {
    "inventory_action": {"max_units": 100},
    "price_update": {"max_change_pct": 10, "allow_increase": false},
    "listing_update": {"fields": ["description", "image_url"]}
  }
}
```

| Key | Meaning |
|---|---|
| `enabled` | `false` is the same as having no file. |
| `brief` | The standing instruction the agent is given at the start of each run. |
| `interval_minutes` | How often a run starts by itself. `0` (the default) means only when someone presses "Run now". Otherwise at least 5. |
| `daily_limit` | The most changes the autopilot may apply in any 24 hours. Default 20. It counts changes, and one change can cover several products. |
| `max_open_changes` | When this many of its proposals are waiting for a person, the agent stops proposing until some are dealt with. Default 10. |
| `rules.inventory_action.max_units` | The most units one restock may add to one product. |
| `rules.price_update.max_change_pct` | The largest price move, as a percentage of the current price. |
| `rules.price_update.allow_increase` | Whether a price rise can be applied without a person. Default `false`. |
| `rules.listing_update.fields` | The listing fields that may be edited: any of `description`, `image_url`, `category`, `brand`, `labels`. |

**Each product is changed at most once in 24 hours per kind of change.** The limits
above are per proposal, and a limit on one proposal is no limit if the agent can split a
restock across twenty proposals or cut a price again on every run. So after the
autopilot restocks a product, a second restock of that product waits until a day has
passed (or for a person); likewise for its price and its listing. `max_units` and
`max_change_pct` are therefore also the most the autopilot can do to one product in a
day.

A kind of change with no rule is never applied without a person. The file is read once,
when the host starts, and checked strictly: an unknown key, or a limit above the one
every change already has (20% for a price, 500 units for a restock), stops the host from
starting and says which key is wrong. Restart the host to pick up a changed file.

## What a run does

1. **The agent proposes.** In a session of its own, the merchant agent reads the brief,
   looks at the store and stages changes, exactly as it would for a person. It cannot
   approve or apply anything.
2. **The policy decides.** After the agent's turn has ended, the host checks each change
   the autopilot staged against the policy. This is a fixed check, not the model.
   - Inside the policy and under the daily limit: approved and applied.
   - Otherwise: left in the approval queue for a person, with the reason recorded.
3. **Everything is recorded.** Each decision is kept with its reason and the version of
   the policy that made it. The portal shows them, and `GET /merchant/autopilot`
   returns them.

Changes the autopilot applied carry `service:autopilot` as the approver and as
`applied_by`, so the change history shows which ones no person approved.

## What is never automatic

- **Promotions and campaigns.** A promotion writes a lasting price and nothing ends it
  (see `docs/enforcement.md`), so it always needs a person. A policy that names either
  is refused.
- **Pausing or reactivating a product.**
- **A restock of a product with no inventory record yet.**
- **Cost, and free-form attributes.**
- **Refunds, payment reconciliation, anything that moves money.**
- **Changes a person proposed in chat.** The autopilot only ever looks at its own
  proposals, and its agent can discard only its own.

## Stopping it

Press **Pause** in the portal, or `POST /merchant/autopilot/pause`. The pause is stored,
so it survives a restart, and it stops both the schedule and "Run now" until someone
resumes it. A run already in progress applies nothing further once the pause is
recorded: the pause is read again before every change. A change being written at that
instant completes.

The autopilot also pauses itself when applying a change fails unexpectedly or leaves a
change part-applied. That change then needs the usual reconciliation, and a person must
resume the autopilot. An ordinary refusal (the price moved since the proposal was
made, say) is recorded as failed and does not pause it; the autopilot does not try that
change again.

## Routes

| Route | What it does | Who |
|---|---|---|
| `GET /merchant/autopilot` | State, policy, last run, recent decisions | any merchant session |
| `POST /merchant/autopilot/run` | One run now | role `merchant_admin` or scope `autopilot:manage` |
| `POST /merchant/autopilot/pause` | Stop until resumed | same |
| `POST /merchant/autopilot/resume` | Start again | same |

In demo authentication every merchant session may use all four. Without a policy file
all four answer 404. Decisions are counted in `icommerce_autopilot_decisions_total`.

An agent turn that runs longer than ten minutes is stopped; the run records that and
still decides what was staged.

Nobody can sign in as the autopilot. In JWT mode a token whose subject starts with
`service:` is refused a merchant session. If a person approves one of the autopilot's
proposals themselves, the autopilot leaves that change to them.

## Known limits

- **The agent step has not been run against a live model in this repository's own
  testing.** The policy step, the record, the pause switch and the schedule are tested;
  the agent's turn is tested with a scripted model. Run it against your model with a
  narrow policy before trusting it with a wide one.
- **One schedule per host process.** With several processes the brief may run more than
  once per interval, and the daily limit and the once-a-day rule can each be exceeded by
  one change per extra process. A change cannot be applied twice.
- **A run starts when the host starts**, then every interval. A host that restarts often
  runs more often than `interval_minutes`; the daily limit still applies.
- **A host stopped while it is writing a change** can leave that change part-applied.
  The next run finds it, pauses, and it needs the usual reconciliation.
- **No model, no proposals.** Without `ANTHROPIC_API_KEY` the agent step is skipped and
  the run says so.
- The decision record needs control schema version 4, a forward-only migration: an
  older host refuses a database that has it.
