"""Two real processes on one store file, applying the same approved change at the same
moment: the host and an MCP server are exactly this. ``tests/test_apply_integrity.py``
covers two handles inside one process; this is the case that one cannot stand in for."""

import asyncio
import json
import subprocess
import sys
import time
from pathlib import Path

from merchant_agent.types import InventoryActionItem, MerchantSessionContext

from engine_backend.merchant import EngineMerchant

ROOT = Path(__file__).resolve().parent.parent
SKU = "TENT-RIDGE-GRN"

CHILD = """
import asyncio, json, sys, time
from pathlib import Path
from merchant_agent.changes import ChangeNotApplicable
from merchant_agent.types import MerchantSessionContext
from engine_backend.kernel import KernelClient
from engine_backend.merchant import EngineMerchant
from engine_backend.store import EngineStore

db, change_id, start_at, config = sys.argv[1], sys.argv[2], float(sys.argv[3]), Path(sys.argv[4])
store = EngineStore(db)
backend = EngineMerchant(
    store, KernelClient(store, config / "kernel-policy.json", config / "kernel-principal.json")
)
session = MerchantSessionContext(session_id="m", merchant_id="acme", operator="user:acme-operator")
time.sleep(max(0.0, start_at - time.time()))
try:
    asyncio.run(backend.apply_change(session, change_id))
    print(json.dumps({"applied": True}))
except ChangeNotApplicable as error:
    print(json.dumps({"applied": False, "why": str(error)}))
"""


def _stock(store):
    return store.commerce.inventory.get_stock(SKU).total_available


def test_two_processes_apply_one_approved_change_exactly_once(store, kernel):
    backend = EngineMerchant(store, kernel)
    session = MerchantSessionContext(
        session_id="m", merchant_id="acme", operator="user:acme-operator"
    )
    before = _stock(store)
    change = asyncio.run(
        backend.stage_inventory_action(
            session, [InventoryActionItem(listing_id=SKU, action="restock", quantity=10)]
        )
    )
    backend.approve(change.change_id, "user:acme-operator")

    # Both children open the store first, then start on the same wall-clock instant.
    start_at = str(time.time() + 4.0)
    children = [
        subprocess.Popen(
            [
                sys.executable,
                "-c",
                CHILD,
                store.db_path,
                change.change_id,
                start_at,
                str(ROOT / "config"),
            ],
            cwd=ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(2)
    ]
    outcomes = []
    for child in children:
        out, err = child.communicate(timeout=60)
        assert child.returncode == 0, err
        outcomes.append(json.loads(out.strip().splitlines()[-1]))

    assert sorted(o["applied"] for o in outcomes) == [False, True], outcomes
    assert _stock(store) == before + 10
