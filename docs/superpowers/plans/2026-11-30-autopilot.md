# Autopilot Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let the merchant agent run on a schedule and have a brand-written policy approve and apply only the changes inside its limits, with everything else left for a person.

**Architecture:** A pure policy module decides `allow`/`hold` for one staged change. A ledger in the control database records decisions and the pause state. A runner in the host does one run: agent turn with the brief (in its own session, as `service:autopilot`), then the policy step through the existing `EngineMerchant.approve` / `apply_change`. Routes, a lifespan interval task and a portal panel sit on top.

**Tech Stack:** Python 3.12, FastAPI, pydantic, SQLite control schema, pytest; Next.js portal with vitest.

**Spec:** `docs/superpowers/specs/2026-11-30-autopilot-design.md`

## Global Constraints

- Never edit `vendor/commerce-agents`.
- Off by default: with no `ICOMMERCE_AUTOPILOT_FILE`, or `"enabled": false`, behaviour is unchanged and every autopilot route answers 404.
- The model never approves. Approval is `EngineMerchant.approve(change_id, "service:autopilot")` called by the runner after the agent turn has ended; the autopilot session's `approved_change_ids` stays empty.
- Only changes whose `created_by == "service:autopilot"` are ever evaluated.
- `promotion` and `campaign` are never allowed; a policy naming them fails to load.
- Listing fields allowed in a policy: `description`, `image_url`, `category`, `brand`, `labels`. Nothing else.
- Inventory actions on field `status`, and restocks of a SKU with no inventory item, are always held.
- Policy limits above `EngineMerchant.config` (`max_price_delta_pct`, `max_restock_quantity`) fail to load.
- Defaults: `daily_limit` 20, `max_open_changes` 10, `interval_minutes` 0 (on demand); a non-zero interval below 5 fails to load.
- Control schema becomes version 4, forward-only.
- Tests first for every task; run with `.venv/bin/python -m pytest -q -p no:cacheprovider`.
- Before each commit: `ruff check .`, `ruff format --check .`, `mypy`, `scripts/check.py`.
- Commit trailer: `Co-Authored-By: Claude Fable 5.2 <noreply@anthropic.com>`.

## Review Focus

1. A policy file edited to something invalid while the host is running: the host keeps the policy it started with; a restart with the bad file refuses to start with a message naming the key. (Task 1)
2. A change with zero items, or an item whose `before`/`after` is not a number where a number is expected: held with a reason, never allowed and never an exception. (Task 1)
3. Two runs triggered at once (interval tick and "run now"): the second answers "already running" and applies nothing. (Task 3)
4. The policy file changes between runs: changes held under the old policy are evaluated again; the daily limit still counts what the old policy applied. (Task 3)
5. The agent turn raises or times out: the run is recorded with that note, the policy step still runs on what is already staged, and the autopilot is not paused. (Task 3)

---

### Task 1: Policy model and evaluation

**Files:**
- Create: `engine_backend/autopilot.py`
- Create: `examples/autopilot.example.json`
- Test: `tests/test_autopilot_policy.py`

**Interfaces:**
- Produces:
  - `AUTOPILOT_FILE_ENV = "ICOMMERCE_AUTOPILOT_FILE"`, `AUTOPILOT_PRINCIPAL = "service:autopilot"`
  - `class AutopilotPolicyError(ValueError)`
  - `class AutopilotPolicy(BaseModel)` (strict, `extra="forbid"`): `enabled: bool = True`, `brief: str` (1–2000 chars), `interval_minutes: int = 0`, `daily_limit: int = 20` (≥1), `max_open_changes: int = 10` (≥1), `rules: Rules`; `Rules` has optional `inventory_action: {max_units: int ≥1}`, `price_update: {max_change_pct: float >0, allow_increase: bool = False}`, `listing_update: {fields: list[Literal["description","image_url","category","brand","labels"]]}` (non-empty).
  - `AutopilotPolicy.digest -> str` (sha256 of the canonical JSON).
  - `load_policy(path: str | None, *, max_price_delta_pct: float, max_restock_quantity: int) -> AutopilotPolicy | None` — `None` when `path` is `None` or the file says `enabled: false`; raises `AutopilotPolicyError` otherwise invalid.
  - `class Verdict(NamedTuple): allowed: bool; reason: str`
  - `evaluate(policy: AutopilotPolicy, change: StagedChange, *, has_inventory_item: Callable[[str], bool]) -> Verdict`

- [ ] **Step 1: Write the failing tests** in `tests/test_autopilot_policy.py`. Build changes with `StagedChange(change_id="c1", kind=..., summary="s", items=[ChangeItem(...)], created_at=now, created_by="service:autopilot")`. Table-driven cases, each asserting `allowed` and a substring of `reason`:
  - restock `before=10, after=50`, `max_units=100` → allowed; `after=200` → held, "100".
  - inventory action on field `status` → held, "pause".
  - restock where `has_inventory_item` returns `False` → held, "inventory record".
  - price `100.00 → 92.00`, `max_change_pct=10` → allowed; `→ 85.00` → held, "10"; `→ 105.00` with `allow_increase=False` → held, "increase"; same with `allow_increase=True` → allowed.
  - listing update on `description` with `fields=["description"]` → allowed; on `unit_cost` → held; two items, one allowed and one not → held.
  - kind `promotion` or `campaign` → held, "never"; kind with no rule → held, "not in the policy".
  - zero items → held; price item with `before="abc"` or `before=None` → held, no exception.
  - loading: unknown key → error naming it; `rules.promotion` → error; `max_change_pct=25` with guardrail 20 → error; `interval_minutes=3` → error; `enabled: false` → `None`; no path → `None`; `examples/autopilot.example.json` loads.
- [ ] **Step 2: Run** `pytest tests/test_autopilot_policy.py` — expect import failure.
- [ ] **Step 3: Implement** the module and the example file (the JSON from the spec, with `listing_update.fields` `["description", "image_url"]`).
- [ ] **Step 4: Run** the test file — expect PASS; then ruff, mypy, `scripts/check.py`.
- [ ] **Step 5: Commit** "Autopilot policy: what the brand allows without a person".

### Task 2: Ledger (control schema 4)

**Files:**
- Modify: `engine_backend/migrations.py` (add `if installed_version < 4:` block; `CONTROL_SCHEMA_VERSION = 4`)
- Modify: `engine_backend/autopilot.py`
- Modify: any test asserting the schema version (search `CONTROL_SCHEMA_VERSION`, `== 3`)
- Test: `tests/test_autopilot_ledger.py`

**Interfaces:**
- Consumes: `EngineStore._control_connection()`, `store.store_id`.
- Produces `class AutopilotLedger(store: EngineStore)` with synchronous methods:
  - `record(run_id: str, change_id: str, kind: str, decision: Literal["applied","held","failed"], reason: str, policy_digest: str) -> None`
  - `applied_since(seconds: int) -> int`
  - `decided(change_id: str) -> list[dict]` (newest first)
  - `recent(limit: int = 50) -> list[dict]`
  - `state() -> dict` with keys `paused: bool, paused_reason, paused_by, updated_at, last_run_id, last_run_at, last_run_note`
  - `pause(reason: str, by: str) -> None`, `resume(by: str) -> None`, `note_run(run_id: str, note: str) -> None`
- Tables exactly as in the spec's "Stored data", plus an index on `(store_id, decided_at)`.

- [ ] **Step 1: Failing tests:** a fresh store has version 4 and both tables; a version-3 database upgrades and keeps its card ledger rows; `record` then `recent` round-trips; `applied_since(86400)` counts only `applied`; `pause` survives a new `EngineStore` on the same file; `resume` clears the reason; `state()` on a store never touched returns `paused False`.
- [ ] **Step 2: Run** — expect failure.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the file and the full suite (schema-version tests elsewhere must be updated, not deleted).
- [ ] **Step 5: Commit** "Autopilot ledger: decisions and the pause switch (control schema 4)".

### Task 3: The runner

**Files:**
- Create: `host/autopilot.py`
- Modify: `engine_backend/merchant.py` only if a read helper is needed (prefer `staging.pending(store)`).
- Test: `tests/test_autopilot_run.py`

**Interfaces:**
- Consumes: Task 1 and 2 names; `EngineMerchant.approve`, `.apply_change`, `staging.pending(store) -> list[StagedChange]`, `MerchantAgent.stream_turn(messages, session, state)`, `store.approvals.record_for(change_id)`.
- Produces:
  - `class OwnChangesOnly` — wraps an `EngineMerchant`; delegates every attribute except `discard_change`, which raises `ChangeNotApplicable` unless the change's `created_by == AUTOPILOT_PRINCIPAL`.
  - `class RunResult(BaseModel)`: `run_id: str`, `status: Literal["ran","off","paused","busy"]`, `agent: Literal["ran","skipped","failed"]`, `note: str`, `decisions: list[dict]`.
  - `class Autopilot(store, merchant, policy: AutopilotPolicy | None, agent_factory: Callable[[Any], MerchantAgent] | None, metrics)` with `enabled: bool`, `async run_once() -> RunResult`, `status() -> dict`, `pause(by, reason="paused by operator")`, `resume(by)`.
  - `agent_factory` receives the wrapped backend and returns a `MerchantAgent`; `None` means no model, so the agent step is skipped.

Behaviour to pin (each a test, using a real `EngineStore` + `EngineMerchant` from the existing `store`/`kernel` fixtures and a stub agent step that stages known changes through `merchant.stage_*` with an autopilot `MerchantSessionContext`):
- in-policy restock → `applied`; the product's stock changed; the change's `applied_by` is `service:autopilot`; approval record's `approved_by` is `service:autopilot`.
- out-of-policy price change → still `staged`, one `held` row; a second run writes no second row; after the policy digest changes it is evaluated again.
- a change staged by `user:acme-operator` is untouched and has no decision row.
- `daily_limit=1` with two in-policy changes → one applied, one held "daily limit"; the held one is applied on a later run once `applied_since` allows (patch the ledger's clock or insert an old row).
- paused → `status "paused"`, nothing applied; `pause` then a new `Autopilot` on the same store is still paused.
- `apply_change` raising `ChangeNotApplicable` → `failed`, not paused, not retried on the next run.
- `apply_change` raising `RuntimeError`, or the approval record ending `reconciliation_required` → `failed` and paused with the reason.
- two concurrent `run_once()` calls (`asyncio.gather`) → one `ran`, one `busy`.
- `max_open_changes` reached → `agent "skipped"` with a note; the policy step still runs.
- agent step raising → `agent "failed"`, note recorded, policy step still runs, not paused.
- with `FakeClient([text_message("Nothing to do.")])` as the model: the brief is the user message of the turn and the session's `operator` is `service:autopilot`.
- `OwnChangesOnly.discard_change` on a person's change raises; on an autopilot change succeeds.
- `policy=None` → `enabled False`, `run_once()` returns `status "off"`.

- [ ] **Step 1: Write the failing tests** listed above.
- [ ] **Step 2: Run** — expect import failure.
- [ ] **Step 3: Implement.** One `asyncio.Lock` for single-run; `run_id = uuid4().hex`; the agent turn is drained fully before the policy step starts; `has_inventory_item` reads `commerce.inventory.get_stock(sku) is not None`; every decision also calls `metrics.autopilot(decision)` (add the counter to `host/metrics.py` following `card_payment`).
- [ ] **Step 4: Run** the file, then the full suite, ruff, mypy, `scripts/check.py`.
- [ ] **Step 5: Commit** "Autopilot runner: the agent proposes, the policy decides".

### Task 4: Host wiring, routes and the interval

**Files:**
- Create: `host/routes/autopilot.py`
- Modify: `host/app.py` (load the policy before the store opens; build `Autopilot`; start/stop the interval task in `lifespan`), `host/context.py` (`autopilot` field, `require_autopilot_operator(request)` — `permits(role="merchant_admin", scope="autopilot:manage")`, demo mode allowed), `host/routes/__init__.py` (register), `host/metrics.py`.
- Test: `tests/test_autopilot_routes.py`

**Interfaces:**
- Consumes: `Autopilot` from Task 3; `load_policy` with `merchant.config.max_price_delta_pct` and `.max_restock_quantity`.
- Produces: `create_app(..., autopilot_policy: AutopilotPolicy | None = None, autopilot_agent_factory=None)` (test seams, env used when omitted); routes `GET /merchant/autopilot`, `POST /merchant/autopilot/run`, `/pause`, `/resume`, all requiring a bound merchant session.
- `GET` body: `{"enabled", "paused", "paused_reason", "policy": {...}|null, "policy_digest", "last_run": {...}|null, "decisions": [...]}`.

- [ ] **Step 1: Failing tests:** all four routes 404 with no policy; `GET` shows the policy and `paused false`; `POST run` returns the `RunResult` and applies an in-policy change staged by the injected agent step; `pause` then `run` → `status "paused"`; `resume` clears it; in JWT mode a token without role or scope gets 403 on the POST routes and 200 on `GET` (use the existing JWT test helpers in `tests/test_auth*.py`); a shopping session gets 403/401 as other merchant routes do; a bad policy file makes `create_app` raise before a database file exists; the interval task calls `run_once` (set `interval_minutes` via a test seam of seconds, e.g. `Autopilot.interval_seconds`, and assert a run is recorded within the lifespan) and is cancelled on shutdown.
- [ ] **Step 2: Run** — expect failure.
- [ ] **Step 3: Implement.** The interval loop catches and logs every exception so one bad run cannot end it.
- [ ] **Step 4: Run** the file, full suite, ruff, mypy, `scripts/check.py`, `scripts/denials.py --db <fresh>`, `scripts/tour.py --db <fresh>` twice.
- [ ] **Step 5: Commit** "Autopilot routes and schedule".

### Task 5: Portal panel

**Files:**
- Create: `web/portal/app/components/Autopilot.tsx`, `Autopilot.test.tsx`
- Modify: `web/portal/lib/api.ts` (`fetchAutopilot`, `runAutopilot`, `pauseAutopilot`, `resumeAutopilot`), `web/portal/lib/types.ts` (`AutopilotStatus`, `AutopilotDecision`), the portal page that renders `CardPayments` (add the panel), and the portal BFF route allow-list if one exists (search `card-payments` under `web/`).
- Read `web/portal/AGENTS.md` and the Next.js docs it points to before editing.

**Interfaces:**
- Consumes: the `GET /merchant/autopilot` body from Task 4.

- [ ] **Step 1: Failing component tests:** renders nothing when the host answers 404; shows "Running" or "Paused: <reason>"; lists decisions with change id, decision and reason; "Pause" calls `pauseAutopilot` then reloads; "Resume" likewise; "Run now" disables while running and shows the run's note; an action that fails shows the host's message.
- [ ] **Step 2: Run** `npm test` — expect failure.
- [ ] **Step 3: Implement**, following `CardPayments.tsx` for structure and class names.
- [ ] **Step 4: Run** `npm run typecheck`, `npm run lint`, `npm test`, both builds; restore `web/*/tsconfig.tsbuildinfo` and `web/*/next-env.d.ts` with `git checkout --`.
- [ ] **Step 5: Commit** "Portal: see and pause the autopilot".

### Task 6: Documentation and end-to-end check

**Files:**
- Create: `docs/autopilot.md`
- Modify: `README.md` (one section linking it), `docs/enforcement.md` (the approval boundary section: with a policy in place some changes are applied without a person, and which), `docs/install.md` (the variable), `CHANGELOG.md` (Unreleased → Added), `scripts/check.py` inputs if it tracks documented env vars or routes.

- [ ] **Step 1:** Write `docs/autopilot.md`: what it does, the policy file key by key, what is never automatic, how to pause, the decision log, the two known limits from the spec, and that the agent step has not run against a live model.
- [ ] **Step 2:** Run `scripts/check.py`; fix any drift it reports.
- [ ] **Step 3:** End to end without a model: start `scripts/run_demo.py --web --tour` with `ICOMMERCE_AUTOPILOT_FILE=examples/autopilot.example.json` on ports 8010/3200/3300, `GET /merchant/autopilot` answers enabled, `POST /merchant/autopilot/run` answers `agent "skipped"`, and `scripts/pw_check.mjs` still passes. Stop only processes whose `/proc/<pid>/cwd` is under the repo.
- [ ] **Step 4:** Full suite and every check from Global Constraints.
- [ ] **Step 5: Commit** "Document the autopilot", push `feature/autopilot`, open a pull request. Do not merge.
