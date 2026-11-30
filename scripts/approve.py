"""Out-of-band operator approval CLI for staged merchant changes.

Writes a persisted :class:`engine_backend.staging.ApprovalRecord` (with operator id,
timestamp, and a SHA-256 digest of the staged items) into the shared SQLite store so an
MCP server or HTTP host running against the same ``--db`` file can apply the approved
change without exposing an approval tool to the model.

Examples::

    python scripts/approve.py --db acme.db --list
    python scripts/approve.py --db acme.db chg-0123456789ab
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys

from merchant_agent.types import ChangeStatus

from engine_backend import staging
from engine_backend.store import EngineStore


async def _list_changes(store: EngineStore) -> int:
    changes = await staging.pending(store)
    approvals = await staging.list_approvals(store)
    if not changes:
        print("No pending staged changes.")
        return 0
    for change in changes:
        approval = approvals.get(change.change_id)
        state = f"APPROVED by {approval.approved_by}" if approval else "PENDING"
        print(f"{change.change_id}  [{state}]  {change.kind.value}: {change.summary}")
    return 0


async def _approve_one(store: EngineStore, change_id: str, operator: str) -> int:
    change = await staging.load(store, change_id)
    if change is None:
        print(f"error: no change with id {change_id!r}", file=sys.stderr)
        return 1
    if change.status is not ChangeStatus.STAGED:
        print(
            f"error: change {change_id} is {change.status.value}, not staged",
            file=sys.stderr,
        )
        return 1
    record = staging.build_approval_sync(store.commerce, change_id, operator)
    print(
        f"Approved {record.change_id} as {record.approved_by} (items_sha256={record.items_sha256})"
    )
    return 0


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, help="path to the store SQLite db file")
    parser.add_argument(
        "--operator",
        default=os.environ.get("ACME_OPERATOR", "user:acme-operator"),
        help="operator identity stamped on the approval record",
    )
    parser.add_argument("--list", action="store_true", help="list pending staged changes")
    parser.add_argument("change_id", nargs="?", help="staged change_id to approve")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    store = EngineStore(args.db)
    if args.list:
        return asyncio.run(_list_changes(store))
    if not args.change_id:
        print("error: pass a change_id or --list", file=sys.stderr)
        return 2
    return asyncio.run(_approve_one(store, args.change_id, args.operator))


if __name__ == "__main__":
    sys.exit(main())
