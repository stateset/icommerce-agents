"""The autopilot's record of what it decided, and its pause switch."""

from __future__ import annotations

import sqlite3

from engine_backend.autopilot import AutopilotLedger
from engine_backend.store import EngineStore


def _version(db_path: str) -> int:
    connection = sqlite3.connect(db_path)
    try:
        return connection.execute(
            "SELECT MAX(version) FROM icommerce_agent_schema_migrations"
        ).fetchone()[0]
    finally:
        connection.close()


def test_a_new_store_has_the_autopilot_tables(db_path, store):
    connection = sqlite3.connect(db_path)
    tables = {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE name LIKE 'icommerce_autopilot_%' "
            "AND type = 'table'"
        )
    }
    connection.close()

    assert _version(db_path) == 4
    assert tables == {"icommerce_autopilot_decisions", "icommerce_autopilot_state"}


def test_a_version_three_database_upgrades_and_keeps_its_data(tmp_path):
    db_path = str(tmp_path / "version-three.db")
    EngineStore(db_path)
    connection = sqlite3.connect(db_path)
    connection.execute("DROP TABLE icommerce_autopilot_decisions")
    connection.execute("DROP TABLE icommerce_autopilot_state")
    connection.execute("DELETE FROM icommerce_agent_schema_migrations WHERE version = 4")
    connection.execute(
        "INSERT INTO icommerce_card_payment_events (payment_id, event, occurred_at) "
        "VALUES ('card_1', 'created', '2026-01-01T00:00:00+00:00')"
    )
    connection.commit()
    connection.close()
    assert _version(db_path) == 3

    ledger = AutopilotLedger(EngineStore(db_path))

    assert _version(db_path) == 4
    assert ledger.state()["paused"] is False
    connection = sqlite3.connect(db_path)
    kept = connection.execute("SELECT count(*) FROM icommerce_card_payment_events").fetchone()[0]
    connection.close()
    assert kept == 1


def test_decisions_are_recorded_and_read_back_newest_first(store):
    ledger = AutopilotLedger(store)
    ledger.record("run1", "c1", "price_update", "held", "over the limit", "d1")
    ledger.record("run1", "c2", "inventory_action", "applied", "inside the policy", "d1")

    recent = ledger.recent()

    assert [row["change_id"] for row in recent] == ["c2", "c1"]
    assert recent[0]["decision"] == "applied" and recent[0]["policy_digest"] == "d1"
    assert [row["decision"] for row in ledger.decided("c1")] == ["held"]
    assert ledger.decided("nope") == []


def test_only_applied_changes_count_toward_the_daily_limit(store):
    ledger = AutopilotLedger(store)
    ledger.record("run1", "c1", "price_update", "held", "r", "d")
    ledger.record("run1", "c2", "price_update", "failed", "r", "d")
    ledger.record("run1", "c3", "price_update", "applied", "r", "d")

    assert ledger.applied_since(86400) == 1
    assert ledger.applied_since(0) == 0


def test_a_pause_survives_a_restart_and_resume_clears_it(db_path, store):
    AutopilotLedger(store).pause("stock looked wrong", "user:acme-operator")

    reopened = AutopilotLedger(EngineStore(db_path))
    state = reopened.state()
    assert state["paused"] is True
    assert state["paused_reason"] == "stock looked wrong"
    assert state["paused_by"] == "user:acme-operator"

    reopened.resume("user:acme-operator")
    assert reopened.state()["paused"] is False
    assert reopened.state()["paused_reason"] is None


def test_the_last_run_is_noted_without_touching_the_pause(store):
    ledger = AutopilotLedger(store)
    ledger.pause("why", "who")

    ledger.note_run("run9", "agent skipped: no model")

    state = ledger.state()
    assert state["last_run_id"] == "run9" and state["last_run_note"] == "agent skipped: no model"
    assert state["last_run_at"] and state["paused"] is True
