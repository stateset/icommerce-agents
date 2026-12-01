"""One autopilot run: the agent proposes, the policy decides, the record shows why."""

from __future__ import annotations

import asyncio

import pytest
from commerce_common.testing import FakeClient, text_message
from merchant_agent.changes import ChangeNotApplicable
from merchant_agent.types import (
    ChangeStatus,
    InventoryActionItem,
    MerchantSessionContext,
    PriceUpdateItem,
)
from merchant_agent_runtime import MerchantAgent

from engine_backend import SKILLS_DIR, staging
from engine_backend.autopilot import AUTOPILOT_PRINCIPAL, AutopilotLedger, AutopilotPolicy
from engine_backend.merchant import EngineMerchant
from engine_backend.store import EngineStore
from host.autopilot import Autopilot, OwnChangesOnly
from host.metrics import HostMetrics

SKU = "TENT-RIDGE-GRN"
OTHER = "TENT-RIDGE-TAN"
PERSON = "user:acme-operator"


def _policy(**overrides) -> AutopilotPolicy:
    body = {
        "brief": "Look after the store.",
        "rules": {
            "inventory_action": {"max_units": 100},
            "price_update": {"max_change_pct": 10},
        },
    } | overrides
    return AutopilotPolicy.model_validate(body)


def _session(store, operator: str = AUTOPILOT_PRINCIPAL) -> MerchantSessionContext:
    return MerchantSessionContext(session_id="s", merchant_id=store.store_id, operator=operator)


class StubAgent:
    """Stands in for the model: runs ``work(backend, session)`` as its one turn."""

    def __init__(self, backend, work=None):
        self.backend, self.work = backend, work
        self.turns: list[tuple[list, MerchantSessionContext]] = []

    async def stream_turn(self, messages, session, state):
        self.turns.append((list(messages), session))
        if self.work is not None:
            await self.work(self.backend, session)
        return
        yield  # pragma: no cover - makes this an async generator


def _autopilot(store, kernel, policy=None, work=None, **kwargs):
    merchant = EngineMerchant(store, kernel)
    agents: list[StubAgent] = []

    def factory(backend):
        agents.append(StubAgent(backend, work))
        return agents[-1]

    autopilot = Autopilot(
        store,
        merchant,
        policy if policy is not None else _policy(),
        factory,
        HostMetrics(),
        **kwargs,
    )
    return autopilot, merchant, agents


async def _restock(backend, session, units=40, sku=SKU):
    item = InventoryActionItem(listing_id=sku, action="restock", quantity=units)
    return await backend.stage_inventory_action(session, [item])


def _stock(store, sku=SKU) -> int:
    return int(store.commerce.inventory.get_stock(sku).total_available)


async def _status(store, change_id) -> ChangeStatus:
    return (await staging.load(store, change_id)).status


async def test_a_change_inside_the_policy_is_applied_as_the_autopilot(store, kernel):
    autopilot, _, _ = _autopilot(store, kernel, work=_restock)
    before = _stock(store)

    result = await autopilot.run_once()

    assert result.status == "ran" and result.agent == "ran"
    [decision] = result.decisions
    assert decision["decision"] == "applied"
    assert _stock(store) == before + 40
    applied = await staging.load(store, decision["change_id"])
    assert applied.status is ChangeStatus.APPLIED and applied.applied_by == AUTOPILOT_PRINCIPAL
    assert store.approvals.record_for(decision["change_id"])["approved_by"] == AUTOPILOT_PRINCIPAL


async def test_a_change_outside_the_policy_waits_for_a_person_and_is_recorded_once(store, kernel):
    async def big(backend, session):
        await _restock(backend, session, units=300)

    autopilot, _, _ = _autopilot(store, kernel, work=big)
    before = _stock(store)

    first = await autopilot.run_once()
    autopilot.agent_factory = None  # no new proposals on the second run
    second = await autopilot.run_once()

    [decision] = first.decisions
    assert decision["decision"] == "held" and "100" in decision["reason"]
    assert await _status(store, decision["change_id"]) is ChangeStatus.STAGED
    assert _stock(store) == before
    assert second.decisions == []
    assert len(AutopilotLedger(store).decided(decision["change_id"])) == 1


async def test_a_held_change_is_looked_at_again_when_the_policy_changes(store, kernel):
    async def big(backend, session):
        await _restock(backend, session, units=300)

    autopilot, merchant, _ = _autopilot(store, kernel, work=big)
    first = await autopilot.run_once()
    wider = _policy(rules={"inventory_action": {"max_units": 400}})

    again = await Autopilot(store, merchant, wider, None, HostMetrics()).run_once()

    assert first.decisions[0]["decision"] == "held"
    assert [d["decision"] for d in again.decisions] == ["applied"]


async def test_a_change_a_person_staged_is_never_touched(store, kernel):
    autopilot, merchant, _ = _autopilot(store, kernel)
    theirs = await _restock(merchant, _session(store, PERSON))

    result = await autopilot.run_once()

    assert result.decisions == []
    assert await _status(store, theirs.change_id) is ChangeStatus.STAGED
    assert AutopilotLedger(store).decided(theirs.change_id) == []


async def test_the_daily_limit_holds_the_rest_until_it_allows_them(store, kernel):
    async def two(backend, session):
        await _restock(backend, session, sku=SKU)
        await _restock(backend, session, sku=OTHER)

    autopilot, merchant, _ = _autopilot(store, kernel, _policy(daily_limit=1), work=two)

    first = await autopilot.run_once()

    assert sorted(d["decision"] for d in first.decisions) == ["applied", "held"]
    held = next(d for d in first.decisions if d["decision"] == "held")
    assert "daily limit" in held["reason"]
    # A day later the limit has room again, and the held change is taken up.
    connection = store._control_connection()
    with connection:
        connection.execute(
            "UPDATE icommerce_autopilot_decisions SET decided_at = '2020-01-01T00:00:00+00:00'"
        )
    connection.close()
    later = await Autopilot(store, merchant, _policy(daily_limit=1), None, HostMetrics()).run_once()
    assert [(d["change_id"], d["decision"]) for d in later.decisions] == [
        (held["change_id"], "applied")
    ]


async def test_a_paused_autopilot_does_nothing_and_stays_paused_across_a_restart(
    db_path, store, kernel
):
    autopilot, _, agents = _autopilot(store, kernel, work=_restock)
    autopilot.pause(PERSON, "checking something")

    result = await autopilot.run_once()

    assert result.status == "paused" and result.decisions == [] and agents == []
    reopened = EngineStore(db_path)
    again, _, _ = _autopilot(reopened, kernel, work=_restock)
    assert (await again.run_once()).status == "paused"
    again.resume(PERSON)
    assert (await again.run_once()).status == "ran"


async def test_an_ordinary_refusal_is_recorded_and_neither_pauses_nor_retries(
    store, kernel, monkeypatch
):
    autopilot, merchant, _ = _autopilot(store, kernel, work=_restock)

    async def refuse(session, change_id):
        raise ChangeNotApplicable("target is already being changed by another apply")

    monkeypatch.setattr(merchant, "apply_change", refuse)
    first = await autopilot.run_once()
    monkeypatch.undo()
    autopilot.agent_factory = None
    second = await autopilot.run_once()

    assert first.decisions[0]["decision"] == "failed"
    assert "already being changed" in first.decisions[0]["reason"]
    assert autopilot.status()["paused"] is False
    assert second.decisions == [], "a failed apply is left for a person"


async def test_an_unexpected_failure_pauses_the_autopilot(store, kernel, monkeypatch):
    autopilot, merchant, _ = _autopilot(store, kernel, work=_restock)

    async def explode(session, change_id):
        raise RuntimeError("engine went away")

    monkeypatch.setattr(merchant, "apply_change", explode)

    result = await autopilot.run_once()

    assert result.decisions[0]["decision"] == "failed"
    status = autopilot.status()
    assert status["paused"] is True and "engine went away" in status["paused_reason"]
    assert status["paused_by"] == AUTOPILOT_PRINCIPAL


async def test_a_change_left_needing_reconciliation_pauses_the_autopilot(
    store, kernel, monkeypatch
):
    autopilot, _, _ = _autopilot(store, kernel, work=_restock)
    from engine_backend import merchant as merchant_module

    async def half_applied(ctx, change, payload):
        raise RuntimeError("stopped part way")

    monkeypatch.setattr(merchant_module, "_apply_change", half_applied)

    result = await autopilot.run_once()

    [decision] = result.decisions
    assert decision["decision"] == "failed"
    assert store.approvals.record_for(decision["change_id"])["state"] == "reconciliation_required"
    assert autopilot.status()["paused"] is True


async def test_only_one_run_happens_at_a_time(store, kernel):
    started, release = asyncio.Event(), asyncio.Event()

    async def slow(backend, session):
        started.set()
        await release.wait()
        await _restock(backend, session)

    autopilot, _, _ = _autopilot(store, kernel, work=slow)
    running = asyncio.create_task(autopilot.run_once())
    await started.wait()

    second = await autopilot.run_once()
    release.set()
    first = await running

    assert second.status == "busy" and second.decisions == []
    assert first.status == "ran" and len(first.decisions) == 1


async def test_the_agent_stops_proposing_while_enough_proposals_wait_for_a_person(store, kernel):
    async def big(backend, session):
        await _restock(backend, session, units=300)

    autopilot, _, agents = _autopilot(store, kernel, _policy(max_open_changes=1), work=big)
    await autopilot.run_once()

    second = await autopilot.run_once()

    assert second.agent == "skipped" and "waiting for a person" in second.note
    assert len(agents) == 1


async def test_a_failed_agent_turn_does_not_stop_the_policy_step_or_pause(store, kernel):
    async def stage_then_fail(backend, session):
        await _restock(backend, session)
        raise RuntimeError("model unavailable")

    autopilot, _, _ = _autopilot(store, kernel, work=stage_then_fail)

    result = await autopilot.run_once()

    assert result.agent == "failed" and "model unavailable" in result.note
    assert [d["decision"] for d in result.decisions] == ["applied"]
    assert autopilot.status()["paused"] is False
    assert autopilot.status()["last_run"]["note"] == result.note


async def test_the_brief_is_the_agents_message_and_it_acts_as_the_autopilot(store, kernel):
    autopilot, _, agents = _autopilot(store, kernel)

    await autopilot.run_once()

    [(messages, session)] = agents[0].turns
    assert messages == [{"role": "user", "content": "Look after the store."}]
    assert session.operator == AUTOPILOT_PRINCIPAL and session.merchant_id == store.store_id


async def test_a_real_agent_with_a_scripted_model_completes_a_run(store, kernel):
    merchant = EngineMerchant(store, kernel)

    def factory(backend):
        return MerchantAgent(
            backend=backend,
            skills_dir=SKILLS_DIR("merchant"),
            client=FakeClient([text_message("Nothing needs doing today.")]),
        )

    result = await Autopilot(store, merchant, _policy(), factory, HostMetrics()).run_once()

    assert result.status == "ran" and result.agent == "ran" and result.decisions == []


async def test_without_a_model_the_agent_step_is_skipped(store, kernel):
    merchant = EngineMerchant(store, kernel)
    await _restock(merchant, _session(store))

    result = await Autopilot(store, merchant, _policy(), None, HostMetrics()).run_once()

    assert result.agent == "skipped" and "no model" in result.note
    assert [d["decision"] for d in result.decisions] == ["applied"]


async def test_without_a_policy_there_is_no_autopilot(store, kernel):
    autopilot = Autopilot(store, EngineMerchant(store, kernel), None, None, HostMetrics())

    assert autopilot.enabled is False
    assert (await autopilot.run_once()).status == "off"
    assert autopilot.status()["enabled"] is False


async def test_the_autopilots_agent_can_discard_only_its_own_proposals(store, kernel):
    merchant = EngineMerchant(store, kernel)
    theirs = await _restock(merchant, _session(store, PERSON))
    own = await _restock(merchant, _session(store), sku=OTHER)
    backend = OwnChangesOnly(merchant)

    with pytest.raises(ChangeNotApplicable, match="person"):
        await backend.discard_change(_session(store), theirs.change_id)
    await backend.discard_change(_session(store), own.change_id)

    assert await _status(store, theirs.change_id) is ChangeStatus.STAGED
    assert await _status(store, own.change_id) is ChangeStatus.DISCARDED
    assert backend.config is merchant.config, "everything else passes through"


async def test_a_price_cut_inside_the_policy_is_applied(store, kernel):
    merchant = EngineMerchant(store, kernel)
    price = float(store.commerce.products.get_variant_by_sku(SKU).price)

    async def cut(backend, session):
        item = PriceUpdateItem(listing_id=SKU, new_price=round(price * 0.95, 2))
        await backend.stage_price_update(session, [item])

    autopilot = Autopilot(
        store, merchant, _policy(), lambda backend: StubAgent(backend, cut), HostMetrics()
    )

    result = await autopilot.run_once()

    assert [d["decision"] for d in result.decisions] == ["applied"], result.decisions


# -- Found in the final review -----------------------------------------------------------


def _age_decisions(store) -> None:
    connection = store._control_connection()
    with connection:
        connection.execute(
            "UPDATE icommerce_autopilot_decisions SET decided_at = '2020-01-01T00:00:00+00:00'"
        )
    connection.close()


async def test_one_product_is_changed_at_most_once_a_day_however_the_agent_splits_it(store, kernel):
    """Twenty restocks of 100 units are a restock of 2000: the per-change limit must
    bound what happens to one product, not what one proposal says."""

    async def three(backend, session):
        for _ in range(3):
            await _restock(backend, session, units=100)

    autopilot, merchant, _ = _autopilot(store, kernel, work=three)
    before = _stock(store)

    first = await autopilot.run_once()

    assert sorted(d["decision"] for d in first.decisions) == ["applied", "held", "held"]
    assert _stock(store) == before + 100
    held = [d for d in first.decisions if d["decision"] == "held"]
    assert all("already changed" in d["reason"] and SKU in d["reason"] for d in held)
    # The next run neither applies them nor records them again.
    later = Autopilot(store, merchant, _policy(), None, HostMetrics())
    assert (await later.run_once()).decisions == []
    assert _stock(store) == before + 100
    # A day on, one more goes through, and only one.
    _age_decisions(store)
    assert [d["decision"] for d in (await later.run_once()).decisions] == ["applied"]
    assert _stock(store) == before + 200


async def test_a_price_cannot_be_walked_down_run_after_run(store, kernel):
    def price() -> float:
        return float(store.commerce.products.get_variant_by_sku(SKU).price)

    async def cut(backend, session):
        item = PriceUpdateItem(listing_id=SKU, new_price=round(price() * 0.92, 2))
        await backend.stage_price_update(session, [item])

    autopilot, _, _ = _autopilot(store, kernel, work=cut)
    start = price()

    first = await autopilot.run_once()
    after_first = price()
    second = await autopilot.run_once()

    assert [d["decision"] for d in first.decisions] == ["applied"]
    assert after_first < start
    assert [d["decision"] for d in second.decisions] == ["held"]
    assert price() == after_first


async def test_a_pause_pressed_while_the_agent_is_working_stops_the_run_applying(store, kernel):
    autopilot, _, _ = _autopilot(store, kernel)

    async def pause_meanwhile(backend, session):
        await _restock(backend, session)
        autopilot.pause(PERSON, "stop")

    autopilot.agent_factory = lambda backend: StubAgent(backend, pause_meanwhile)
    before = _stock(store)

    result = await autopilot.run_once()

    assert result.decisions == [] and _stock(store) == before
    assert "paused" in result.note


async def test_a_refused_apply_does_not_leave_an_approval_behind(store, kernel, monkeypatch):
    autopilot, merchant, _ = _autopilot(store, kernel, work=_restock)

    async def refuse(session, change_id):
        raise ChangeNotApplicable("target is already being changed by another apply")

    monkeypatch.setattr(merchant, "apply_change", refuse)

    result = await autopilot.run_once()

    change_id = result.decisions[0]["change_id"]
    assert change_id not in store.approvals.approved_ids()
    assert store.approvals.record_for(change_id) is None


async def test_an_agent_turn_that_never_ends_is_cut_off(store, kernel):
    async def hang(backend, session):
        await _restock(backend, session)
        await asyncio.Event().wait()

    autopilot, _, _ = _autopilot(store, kernel, work=hang, agent_timeout_seconds=0.2)

    result = await asyncio.wait_for(autopilot.run_once(), timeout=20)

    assert result.agent == "failed" and "timed out" in result.note
    assert [d["decision"] for d in result.decisions] == ["applied"]
    assert (await autopilot.run_once()).status == "ran", "the next run is not blocked"


async def test_a_change_a_person_already_approved_is_left_to_that_person(store, kernel):
    merchant = EngineMerchant(store, kernel)
    change = await _restock(merchant, _session(store))
    merchant.approve(change.change_id, PERSON)

    result = await Autopilot(store, merchant, _policy(), None, HostMetrics()).run_once()

    assert [d["decision"] for d in result.decisions] == ["held"]
    assert "person" in result.decisions[0]["reason"]
    assert store.approvals.record_for(change.change_id)["approved_by"] == PERSON
    assert await _status(store, change.change_id) is ChangeStatus.STAGED
