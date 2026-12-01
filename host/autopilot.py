"""One autopilot run: the merchant agent proposes, the brand's policy decides.

The run has two steps and they are kept apart on purpose. First the merchant agent gets
the brand's standing brief as its message and takes one turn, in a session of its own
bound to ``service:autopilot``. It can read the store and stage changes, as it can for
a person; it cannot approve or apply, because its session is never given an approved
change id. Only when that turn has ended does the second step run: a fixed policy check
(``engine_backend.autopilot.evaluate``) over the changes the autopilot staged. What the
policy allows is approved and applied through the same ``EngineMerchant.approve`` and
``apply_change`` an operator's approval uses, so the proposal digest, the single-use
approval, the stale-value refusal and the guardrails all still apply. Everything else
is left staged for a person.

Changes a person staged are never looked at here.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import AsyncIterator, Callable
from typing import Any, Literal, Protocol

from merchant_agent.changes import ChangeNotApplicable, GuardrailViolation
from merchant_agent.types import (
    ActorKind,
    MerchantSessionContext,
    MerchantSessionState,
    StagedChange,
)
from pydantic import BaseModel, Field

from engine_backend import staging
from engine_backend.autopilot import (
    AUTOPILOT_PRINCIPAL,
    AutopilotLedger,
    AutopilotPolicy,
    Decision,
    evaluate,
)
from engine_backend.merchant import EngineMerchant
from engine_backend.store import EngineStore

from .metrics import HostMetrics

logger = logging.getLogger(__name__)

DAY_SECONDS = 86400
DAILY_LIMIT = "daily limit"


class TurnAgent(Protocol):
    def stream_turn(
        self, messages: list[dict[str, Any]], session: Any, state: Any
    ) -> AsyncIterator[Any]: ...


AgentFactory = Callable[[Any], TurnAgent]


class OwnChangesOnly:
    """The merchant backend as the autopilot's agent sees it: everything passes through
    except ``discard_change``, which works only on changes the autopilot staged. The
    agent's tools can list every pending change, and an unattended run must not be able
    to throw away a proposal a person made."""

    def __init__(self, merchant: EngineMerchant) -> None:
        self._merchant = merchant

    def __getattr__(self, name: str) -> Any:
        return getattr(self._merchant, name)

    async def discard_change(
        self,
        session: MerchantSessionContext,
        change_id: str,
        actor_kind: ActorKind = ActorKind.OPERATOR,
    ) -> StagedChange:
        change = await staging.load(self._merchant.store, change_id)
        if change is not None and change.created_by != AUTOPILOT_PRINCIPAL:
            raise ChangeNotApplicable(
                f"change {change_id} was proposed by a person and only a person can discard it"
            )
        return await self._merchant.discard_change(session, change_id, actor_kind)


class RunResult(BaseModel):
    run_id: str
    status: Literal["ran", "off", "paused", "busy"]
    agent: Literal["ran", "skipped", "failed"] = "skipped"
    note: str = ""
    decisions: list[dict[str, Any]] = Field(default_factory=list)


class Autopilot:
    def __init__(
        self,
        store: EngineStore,
        merchant: EngineMerchant,
        policy: AutopilotPolicy | None,
        agent_factory: AgentFactory | None,
        metrics: HostMetrics,
        *,
        interval_seconds: float | None = None,
    ) -> None:
        self.store = store
        self.merchant = merchant
        self.policy = policy
        self.agent_factory = agent_factory
        self.metrics = metrics
        self.ledger = AutopilotLedger(store)
        # A test seam; a deployment sets the interval in its policy file.
        self.interval_seconds = (
            interval_seconds
            if interval_seconds is not None
            else (policy.interval_minutes * 60 if policy is not None else 0)
        )
        self._running = asyncio.Lock()

    @property
    def enabled(self) -> bool:
        return self.policy is not None

    # -- Operator controls -------------------------------------------------------------

    def pause(self, by: str, reason: str = "paused by operator") -> None:
        self.ledger.pause(reason, by)

    def resume(self, by: str) -> None:
        self.ledger.resume(by)

    def status(self) -> dict[str, Any]:
        state = self.ledger.state()
        last_run = None
        if state["last_run_id"] is not None:
            last_run = {
                "run_id": state["last_run_id"],
                "at": state["last_run_at"],
                "note": state["last_run_note"],
            }
        return {
            "enabled": self.enabled,
            "paused": state["paused"],
            "paused_reason": state["paused_reason"],
            "paused_by": state["paused_by"],
            "policy": self.policy.model_dump(mode="json") if self.policy else None,
            "policy_digest": self.policy.digest if self.policy else None,
            "last_run": last_run,
            "decisions": self.ledger.recent(),
        }

    # -- A run --------------------------------------------------------------------------

    async def run_once(self) -> RunResult:
        run_id = uuid.uuid4().hex
        if self.policy is None:
            return RunResult(run_id=run_id, status="off", note="no autopilot policy is configured")
        state = self.ledger.state()
        if state["paused"]:
            return RunResult(
                run_id=run_id, status="paused", note=f"paused: {state['paused_reason']}"
            )
        if self._running.locked():
            return RunResult(run_id=run_id, status="busy", note="a run is already in progress")
        async with self._running:
            agent, note = await self._agent_step(run_id, self.policy)
            decisions = await self._policy_step(run_id, self.policy)
            self.ledger.note_run(run_id, note)
            return RunResult(
                run_id=run_id, status="ran", agent=agent, note=note, decisions=decisions
            )

    async def run_forever(self) -> None:
        """The schedule: a run, then the interval, for as long as the host is up. A run
        that raises is logged and the schedule carries on."""
        while True:
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("autopilot run failed; the schedule continues")
            await asyncio.sleep(self.interval_seconds)

    async def _own_staged(self) -> list[StagedChange]:
        changes = await staging.pending(self.store)
        own = [change for change in changes if change.created_by == AUTOPILOT_PRINCIPAL]
        return sorted(own, key=lambda change: change.created_at)

    async def _agent_step(
        self, run_id: str, policy: AutopilotPolicy
    ) -> tuple[Literal["ran", "skipped", "failed"], str]:
        waiting = len(await self._own_staged())
        if waiting >= policy.max_open_changes:
            return "skipped", (
                f"agent skipped: {waiting} of its proposals are already waiting for a person"
            )
        if self.agent_factory is None:
            return "skipped", "agent skipped: no model is configured"
        session = MerchantSessionContext(
            session_id=f"autopilot-{run_id}",
            merchant_id=self.store.store_id,
            operator=AUTOPILOT_PRINCIPAL,
        )
        # A fresh state every run, and never any approved change ids: the agent's own
        # `apply_change` is refused, as it is for a person's session before approval.
        state = MerchantSessionState()
        try:
            agent = self.agent_factory(OwnChangesOnly(self.merchant))
            messages: list[dict[str, Any]] = [{"role": "user", "content": policy.brief}]
            async for _ in agent.stream_turn(messages, session, state):
                pass
        except Exception as error:
            logger.exception("autopilot agent turn failed run_id=%s", run_id)
            return "failed", f"agent turn failed: {type(error).__name__}: {error}"
        return "ran", "agent turn completed"

    def _settled(self, change_id: str, digest: str) -> bool:
        """Whether an earlier run already dealt with this change, so this one leaves it."""
        history = self.ledger.decided(change_id)
        if any(row["decision"] == "failed" for row in history):
            return True  # a failed apply is a person's to look at, never retried here
        latest = next((row for row in history if row["policy_digest"] == digest), None)
        return (
            latest is not None
            and latest["decision"] == "held"
            and not latest["reason"].startswith(DAILY_LIMIT)
        )

    async def _policy_step(self, run_id: str, policy: AutopilotPolicy) -> list[dict[str, Any]]:
        decisions: list[dict[str, Any]] = []
        digest = policy.digest

        def decide(change: StagedChange, decision: Decision, reason: str) -> None:
            self.ledger.record(
                run_id, change.change_id, change.kind.value, decision, reason, digest
            )
            self.metrics.autopilot(decision)
            decisions.append(
                {
                    "change_id": change.change_id,
                    "kind": change.kind.value,
                    "summary": change.summary,
                    "decision": decision,
                    "reason": reason,
                }
            )

        for change in await self._own_staged():
            if self._settled(change.change_id, digest):
                continue
            known = await self._with_inventory(change)
            verdict = evaluate(policy, change, has_inventory_item=known.__contains__)
            if not verdict.allowed:
                decide(change, "held", verdict.reason)
                continue
            if self.ledger.applied_since(DAY_SECONDS) >= policy.daily_limit:
                history = self.ledger.decided(change.change_id)
                already = history and history[0]["reason"].startswith(DAILY_LIMIT)
                if not already:  # say it once, not on every run
                    decide(
                        change,
                        "held",
                        f"{DAILY_LIMIT} of {policy.daily_limit} applied changes reached",
                    )
                continue
            trouble = await self._approve_and_apply(change, decide)
            if trouble is not None:
                self.ledger.pause(trouble, AUTOPILOT_PRINCIPAL)
                logger.error("autopilot paused itself run_id=%s reason=%s", run_id, trouble)
                break
        return decisions

    async def _with_inventory(self, change: StagedChange) -> set[str]:
        """The change's targets that already have an inventory record."""
        targets = sorted({item.target for item in change.items})

        def read(commerce: Any) -> set[str]:
            return {sku for sku in targets if commerce.inventory.get_stock(sku) is not None}

        return await self.store.call(read)

    async def _approve_and_apply(
        self, change: StagedChange, decide: Callable[[StagedChange, Decision, str], None]
    ) -> str | None:
        """Approve and apply one allowed change. Returns why the autopilot must pause,
        or ``None``."""
        session = MerchantSessionContext(
            session_id=f"autopilot-apply-{change.change_id}",
            merchant_id=self.store.store_id,
            operator=AUTOPILOT_PRINCIPAL,
        )
        try:
            self.merchant.approve(change.change_id, AUTOPILOT_PRINCIPAL)
            await self.merchant.apply_change(session, change.change_id)
        except (ChangeNotApplicable, GuardrailViolation) as error:
            # Refused before anything was written: a stale value, a change another
            # process is applying, a guardrail. Routine; a person can pick it up.
            decide(change, "failed", str(error))
            return self._needs_reconciliation(change)
        except Exception as error:
            reason = f"{type(error).__name__}: {error}"
            decide(change, "failed", reason)
            return f"applying {change.change_id} failed unexpectedly: {reason}"
        decide(change, "applied", "inside the policy")
        return None

    def _needs_reconciliation(self, change: StagedChange) -> str | None:
        record = self.store.approvals.record_for(change.change_id)
        if record is not None and record["state"] == "reconciliation_required":
            return f"change {change.change_id} was left part-applied and needs reconciliation"
        return None
