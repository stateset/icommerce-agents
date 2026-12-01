"""The autopilot over HTTP: status, run now, pause and resume, and the schedule."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from merchant_agent.types import InventoryActionItem

from engine_backend.autopilot import AUTOPILOT_FILE_ENV, AutopilotPolicy, AutopilotPolicyError
from host.app import create_app
from tests.test_auth import _bearer, _config, _token

SKU = "TENT-RIDGE-GRN"
POLICY = AutopilotPolicy.model_validate(
    {"brief": "Look after the store.", "rules": {"inventory_action": {"max_units": 100}}}
)


class StagingAgent:
    """Stands in for the model: stages one restock of ``units`` each turn."""

    def __init__(self, backend, units: int = 40):
        self.backend, self.units = backend, units

    async def stream_turn(self, messages, session, state):
        item = InventoryActionItem(listing_id=SKU, action="restock", quantity=self.units)
        await self.backend.stage_inventory_action(session, [item])
        return
        yield  # pragma: no cover


def _client(engine_db, policy=POLICY, factory=StagingAgent, **kwargs) -> TestClient:
    app = create_app(
        engine_db("store.db"), autopilot_policy=policy, autopilot_agent_factory=factory, **kwargs
    )
    return TestClient(app)


def _merchant(client) -> dict[str, str]:
    return {"X-Session-Id": client.post("/merchant/session").json()["session_id"]}


def test_without_a_policy_every_autopilot_route_is_absent(engine_db, monkeypatch):
    monkeypatch.delenv(AUTOPILOT_FILE_ENV, raising=False)
    client = TestClient(create_app(engine_db("store.db")))
    merchant = _merchant(client)

    assert client.get("/merchant/autopilot", headers=merchant).status_code == 404
    for action in ("run", "pause", "resume"):
        assert client.post(f"/merchant/autopilot/{action}", headers=merchant).status_code == 404


def test_the_status_shows_the_policy_in_force(engine_db):
    client = _client(engine_db)

    status = client.get("/merchant/autopilot", headers=_merchant(client))

    assert status.status_code == 200
    body = status.json()
    assert body["enabled"] is True and body["paused"] is False
    assert body["policy"]["rules"]["inventory_action"] == {"max_units": 100}
    assert body["policy_digest"] == POLICY.digest
    assert body["last_run"] is None and body["decisions"] == []


def test_run_now_applies_what_the_policy_allows(engine_db):
    client = _client(engine_db)
    merchant = _merchant(client)

    ran = client.post("/merchant/autopilot/run", headers=merchant)

    assert ran.status_code == 200, ran.text
    body = ran.json()
    assert body["status"] == "ran" and body["agent"] == "ran"
    assert [d["decision"] for d in body["decisions"]] == ["applied"]
    status = client.get("/merchant/autopilot", headers=merchant).json()
    assert status["last_run"]["run_id"] == body["run_id"]
    assert status["decisions"][0]["decision"] == "applied"
    changes = client.get("/merchant/changes", headers=merchant).json()
    assert "service:autopilot" in json.dumps(changes)


def test_pause_stops_runs_until_someone_resumes(engine_db):
    client = _client(engine_db)
    merchant = _merchant(client)

    paused = client.post("/merchant/autopilot/pause", headers=merchant)
    assert paused.status_code == 200 and paused.json()["paused"] is True
    assert paused.json()["paused_by"] == "user:acme-operator"
    assert client.post("/merchant/autopilot/run", headers=merchant).json()["status"] == "paused"

    resumed = client.post("/merchant/autopilot/resume", headers=merchant)
    assert resumed.json()["paused"] is False
    assert client.post("/merchant/autopilot/run", headers=merchant).json()["status"] == "ran"


def test_the_routes_need_a_merchant_session(engine_db):
    client = _client(engine_db)
    shopper = {"X-Session-Id": client.post("/shopping/session").json()["session_id"]}

    assert client.get("/merchant/autopilot").status_code == 401
    assert client.get("/merchant/autopilot", headers=shopper).status_code == 401
    assert client.post("/merchant/autopilot/run", headers=shopper).status_code == 401


def test_managing_the_autopilot_needs_the_role_or_the_scope(engine_db):
    client = _client(engine_db, auth_config=_config())

    def session(**claims) -> dict[str, str]:
        token = _bearer(_token(subject="identity:m", store_id="store:acme", **claims))
        opened = client.post("/merchant/session", headers=token)
        assert opened.status_code == 200, opened.text
        return {**token, "X-Session-Id": opened.json()["session_id"]}

    plain = session(roles=["merchant"])
    assert client.get("/merchant/autopilot", headers=plain).status_code == 200
    for action in ("run", "pause", "resume"):
        refused = client.post(f"/merchant/autopilot/{action}", headers=plain)
        assert refused.status_code == 403, action

    scoped = session(roles=["merchant"], scope="autopilot:manage")
    assert client.post("/merchant/autopilot/pause", headers=scoped).status_code == 200
    admin = session(roles=["merchant", "merchant_admin"])
    assert client.post("/merchant/autopilot/resume", headers=admin).status_code == 200


def test_a_bad_policy_file_stops_the_host_before_a_database_exists(tmp_path, monkeypatch):
    policy = tmp_path / "autopilot.json"
    policy.write_text(json.dumps({"brief": "x", "rules": {"promotion": {}}}))
    monkeypatch.setenv(AUTOPILOT_FILE_ENV, str(policy))
    db_path = tmp_path / "new.db"

    with pytest.raises(AutopilotPolicyError, match="promotion"):
        create_app(str(db_path))

    assert not db_path.exists()


def test_the_policy_file_named_in_the_environment_is_used(engine_db, tmp_path, monkeypatch):
    example = Path(__file__).resolve().parent.parent / "examples" / "autopilot.example.json"
    monkeypatch.setenv(AUTOPILOT_FILE_ENV, str(example))
    client = TestClient(create_app(engine_db("store.db")))

    status = client.get("/merchant/autopilot", headers=_merchant(client)).json()

    assert status["enabled"] is True and status["policy"]["interval_minutes"] == 60


def test_the_schedule_runs_by_itself_and_stops_with_the_host(engine_db):
    app = create_app(
        engine_db("store.db"),
        autopilot_policy=POLICY,
        autopilot_agent_factory=StagingAgent,
        autopilot_interval_seconds=0.05,
    )
    with TestClient(app) as client:
        merchant = _merchant(client)
        deadline = time.monotonic() + 10
        status = client.get("/merchant/autopilot", headers=merchant).json()
        while status["last_run"] is None and time.monotonic() < deadline:
            time.sleep(0.05)
            status = client.get("/merchant/autopilot", headers=merchant).json()
        assert status["last_run"] is not None, "the schedule never ran"
    task = app.state.context.autopilot_task
    assert task is not None and task.done()


def test_a_run_that_raises_does_not_end_the_schedule(engine_db):
    app = create_app(
        engine_db("store.db"),
        autopilot_policy=POLICY,
        autopilot_agent_factory=StagingAgent,
        autopilot_interval_seconds=0.05,
    )
    autopilot = app.state.context.autopilot
    real, calls = autopilot.run_once, []

    async def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("first run blew up")
        return await real()

    autopilot.run_once = flaky
    with TestClient(app):
        deadline = time.monotonic() + 10
        while len(calls) < 2 and time.monotonic() < deadline:
            time.sleep(0.05)
    assert len(calls) >= 2


def test_the_decisions_are_counted_in_the_metrics(engine_db):
    client = _client(engine_db)
    client.post("/merchant/autopilot/run", headers=_merchant(client))

    rendered = client.app.state.context.metrics.render()

    assert 'icommerce_autopilot_decisions_total{decision="applied"} 1' in rendered


def test_nobody_can_sign_in_as_the_autopilot(engine_db):
    """The autopilot applies what `service:autopilot` staged, so no token may open a
    merchant session under a `service:` name."""
    client = _client(engine_db, auth_config=_config())
    token = _bearer(_token(subject="service:autopilot", store_id="store:acme", roles=["merchant"]))

    refused = client.post("/merchant/session", headers=token)

    assert refused.status_code == 403
    assert "reserved" in refused.json()["detail"]
