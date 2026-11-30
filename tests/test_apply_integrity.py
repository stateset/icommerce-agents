"""What ``EngineMerchant.apply_change`` must hold regardless of who calls it or how
often: a staged figure that has gone stale is not applied, a change whose live write
already ran is never written a second time, an apply and a discard of one change cannot
both succeed, and an approval covers exactly what the apply will write."""

import asyncio
from datetime import UTC, datetime

import pytest
from merchant_agent.changes import ChangeNotApplicable
from merchant_agent.types import (
    CampaignDraft,
    ChangeStatus,
    InventoryActionItem,
    MerchantSessionContext,
    PriceUpdateItem,
)

from engine_backend import staging
from engine_backend.merchant import EngineMerchant
from engine_backend.store import EngineStore

OPERATOR = "user:acme-operator"
SKU = "TENT-RIDGE-TAN"
STOCKED_SKU = "TENT-RIDGE-GRN"


def session():
    return MerchantSessionContext(session_id="m-1", merchant_id="acme", operator=OPERATOR)


def _price(store, sku=SKU):
    return store.commerce.products.get_variant_by_sku(sku).price


def _stock(store, sku=STOCKED_SKU):
    return store.commerce.inventory.get_stock(sku).total_available


async def _approved_restock(backend, quantity=10):
    change = await backend.stage_inventory_action(
        session(),
        [InventoryActionItem(listing_id=STOCKED_SKU, action="restock", quantity=quantity)],
    )
    backend.approve(change.change_id, OPERATOR)
    return change


async def test_a_price_change_staged_against_a_price_that_has_since_moved_is_refused(store, kernel):
    """Both changes are within the 20% cap measured from 219.00. Applied in sequence the
    second would be a 43.9% jump from the live 180.00 -- the cap has to be measured from
    the price the store has now, not the one it had at stage time."""
    backend = EngineMerchant(store, kernel)
    up = await backend.stage_price_update(
        session(), [PriceUpdateItem(listing_id=SKU, new_price=259.00)]
    )
    down = await backend.stage_price_update(
        session(), [PriceUpdateItem(listing_id=SKU, new_price=180.00)]
    )
    for change in (up, down):
        backend.approve(change.change_id, OPERATOR)

    await backend.apply_change(session(), down.change_id)
    with pytest.raises(ChangeNotApplicable, match="since it was staged"):
        await backend.apply_change(session(), up.change_id)

    assert _price(store) == 180.00
    assert (await staging.load(store, up.change_id)).status is ChangeStatus.STAGED


async def test_an_apply_whose_live_write_ran_is_never_written_again(store, kernel, monkeypatch):
    backend = EngineMerchant(store, kernel)
    before = _stock(store)
    change = await _approved_restock(backend)

    real_save = staging.save
    failed = False

    async def save_that_fails_recording_the_apply(store_, change_, **kwargs):
        nonlocal failed
        if change_.status is ChangeStatus.APPLIED and not failed:
            failed = True
            raise RuntimeError("the process died after the live write")
        return await real_save(store_, change_, **kwargs)

    monkeypatch.setattr(staging, "save", save_that_fails_recording_the_apply)
    with pytest.raises(RuntimeError):
        await backend.apply_change(session(), change.change_id)
    assert _stock(store) == before + 10

    with pytest.raises(ChangeNotApplicable, match="did not complete"):
        await backend.apply_change(session(), change.change_id)
    assert _stock(store) == before + 10


async def test_an_apply_refused_before_any_live_write_can_be_retried(store, kernel, monkeypatch):
    """The other half of the rule above: a failure that wrote nothing leaves the change
    as it was, so fixing the cause and applying again still works."""
    backend = EngineMerchant(store, kernel)
    before = _stock(store)
    change = await _approved_restock(backend)

    def refuse(*_args, **_kwargs):
        raise RuntimeError("the engine is unavailable")

    with monkeypatch.context() as patched:
        patched.setattr("engine_backend.apply._adjust_stock", refuse)
        with pytest.raises(RuntimeError):
            await backend.apply_change(session(), change.change_id)
    assert _stock(store) == before

    applied = await backend.apply_change(session(), change.change_id)
    assert applied.status is ChangeStatus.APPLIED
    assert _stock(store) == before + 10


async def test_an_apply_and_a_discard_of_one_change_cannot_both_succeed(store, kernel):
    backend = EngineMerchant(store, kernel)
    before = _stock(store)
    change = await _approved_restock(backend)

    results = await asyncio.gather(
        backend.apply_change(session(), change.change_id),
        backend.discard_change(session(), change.change_id),
        return_exceptions=True,
    )

    refused = [r for r in results if isinstance(r, ChangeNotApplicable)]
    assert len(refused) == 1, results
    final = await staging.load(store, change.change_id)
    assert _stock(store) == (before + 10 if final.status is ChangeStatus.APPLIED else before)


async def test_two_handles_on_one_store_file_apply_a_change_once(store, kernel):
    """The host, an MCP server and ``scripts/approve.py`` each open the store file on
    their own; the per-change lock has to reach across them, not stop at one handle."""
    first = EngineMerchant(store, kernel)
    second = EngineMerchant(EngineStore(store.db_path), kernel)
    before = _stock(store)
    change = await _approved_restock(first)

    results = await asyncio.gather(
        first.apply_change(session(), change.change_id),
        second.apply_change(session(), change.change_id),
        return_exceptions=True,
    )

    assert sum(isinstance(r, ChangeNotApplicable) for r in results) == 1, results
    assert _stock(store) == before + 10


async def test_an_approval_does_not_cover_a_draft_edited_after_it(store, kernel):
    """A campaign apply writes from the stored draft, not from ``items`` -- so the
    approval has to be bound to the draft too."""
    backend = EngineMerchant(store, kernel)
    change = await backend.stage_campaign(
        session(), CampaignDraft(name="Spring push", budget=500.0)
    )
    backend.approve(change.change_id, OPERATOR)

    draft = await staging.load_change_payload(store, change.change_id)
    await staging.save(store, change, payload={**draft, "name": "Something else entirely"})

    with pytest.raises(ChangeNotApplicable, match="modified after approval"):
        await backend.apply_change(session(), change.change_id)
    assert await backend.get_campaign_performance(session()) == []


async def test_an_approval_bound_to_nothing_approves_nothing(store, kernel):
    backend = EngineMerchant(store, kernel)
    change = await backend.stage_price_update(
        session(), [PriceUpdateItem(listing_id=SKU, new_price=199.00)]
    )
    await staging.save_approval(
        store,
        staging.ApprovalRecord(
            change_id=change.change_id, approved_by=OPERATOR, approved_at=datetime.now(UTC)
        ),
    )

    with pytest.raises(ChangeNotApplicable, match="not bound"):
        await backend.apply_change(session(), change.change_id)
    assert _price(store) == 219.00


async def test_approving_an_unknown_change_is_refused(store, kernel):
    backend = EngineMerchant(store, kernel)
    with pytest.raises(ChangeNotApplicable):
        await backend.approve_async("chg-nope", OPERATOR)
    assert await staging.load_approval(store, "chg-nope") is None
