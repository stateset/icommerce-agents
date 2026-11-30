"""``scripts/approve.py``: the out-of-band approval surface for the MCP path."""

import asyncio

from merchant_agent.config import MerchantAgentConfig
from merchant_agent.types import ChangeStatus, MerchantSessionContext, PriceUpdateItem

from engine_backend import staging
from engine_backend.merchant import EngineMerchant
from scripts import approve

OPERATOR = "user:someone-else"


def _stage(store):
    return asyncio.run(
        staging.stage_price_update(
            store,
            MerchantAgentConfig(),
            "user:acme-operator",
            [PriceUpdateItem(listing_id="TENT-RIDGE-TAN", new_price=199.00)],
        )
    )


def test_approving_from_the_cli_lets_a_separate_backend_apply(store, kernel, capsys):
    change = _stage(store)

    assert approve.main(["--db", store.db_path, "--operator", OPERATOR, change.change_id]) == 0

    record = asyncio.run(staging.load_approval(store, change.change_id))
    assert record.approved_by == OPERATOR
    assert record.items_sha256 and record.items_sha256 in capsys.readouterr().out
    session = MerchantSessionContext(session_id="m", merchant_id="acme", operator=OPERATOR)
    applied = asyncio.run(EngineMerchant(store, kernel).apply_change(session, change.change_id))
    assert applied.status is ChangeStatus.APPLIED


def test_an_unknown_change_id_exits_non_zero_and_approves_nothing(store, capsys):
    assert approve.main(["--db", store.db_path, "chg-nope"]) == 1
    assert "no change" in capsys.readouterr().err
    assert asyncio.run(staging.list_approvals(store)) == {}


def test_list_shows_what_is_pending_and_what_is_approved(store, capsys):
    pending = _stage(store)
    approved = _stage(store)
    approve.main(["--db", store.db_path, approved.change_id])
    capsys.readouterr()

    assert approve.main(["--db", store.db_path, "--list"]) == 0

    lines = capsys.readouterr().out.splitlines()
    assert any(pending.change_id in line and "PENDING" in line for line in lines)
    assert any(approved.change_id in line and "APPROVED" in line for line in lines)


def test_no_change_id_and_no_list_is_a_usage_error(store):
    assert approve.main(["--db", store.db_path]) == 2
