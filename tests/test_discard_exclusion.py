"""A discard and an apply of one staged change exclude each other: whichever starts
second is refused, and a discard never reports success for a change that went live."""

import asyncio

import pytest
from merchant_agent.changes import ChangeNotApplicable
from merchant_agent.types import ChangeStatus, InventoryActionItem, MerchantSessionContext

from engine_backend import staging
from engine_backend.merchant import EngineMerchant

OPERATOR = "user:acme-operator"
SKU = "TENT-RIDGE-GRN"


def session():
    return MerchantSessionContext(session_id="m-1", merchant_id="acme", operator=OPERATOR)


def _stock(store):
    return store.commerce.inventory.get_stock(SKU).total_available


async def _approved_restock(backend):
    change = await backend.stage_inventory_action(
        session(), [InventoryActionItem(listing_id=SKU, action="restock", quantity=10)]
    )
    backend.approve(change.change_id, OPERATOR)
    return change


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


async def test_a_change_awaiting_reconciliation_cannot_be_discarded_around_it(
    store, kernel, monkeypatch
):
    """An apply that wrote live state and then failed is parked for the operator's
    reconciliation route. Discarding it through the tool would record 'nothing
    happened' for a change whose restock is already in the ledger."""
    backend = EngineMerchant(store, kernel)
    before = _stock(store)
    change = await _approved_restock(backend)

    real_save = staging.save

    async def save_that_fails_recording_the_apply(store_, change_, **kwargs):
        if change_.status is ChangeStatus.APPLIED:
            raise RuntimeError("the process died after the live write")
        return await real_save(store_, change_, **kwargs)

    monkeypatch.setattr(staging, "save", save_that_fails_recording_the_apply)
    with pytest.raises(RuntimeError):
        await backend.apply_change(session(), change.change_id)
    assert _stock(store) == before + 10
    assert store.approvals.record_for(change.change_id)["state"] == "reconciliation_required"

    with pytest.raises(ChangeNotApplicable, match="reconciliation"):
        await backend.discard_change(session(), change.change_id)
    assert (await staging.load(store, change.change_id)).status is ChangeStatus.STAGED


async def test_an_unapproved_change_still_discards(store, kernel):
    backend = EngineMerchant(store, kernel)
    change = await backend.stage_inventory_action(
        session(), [InventoryActionItem(listing_id=SKU, action="restock", quantity=10)]
    )
    discarded = await backend.discard_change(session(), change.change_id)
    assert discarded.status is ChangeStatus.DISCARDED
