"""Sessions and locks are held in process memory; neither may grow without bound."""

import gc

import pytest
from fastapi.testclient import TestClient
from shopping_agent.types import ShoppingSessionContext

from engine_backend.seed import seed_store
from engine_backend.store import EngineStore
from engine_backend.storefront import EngineStorefront
from host.app import create_app
from scripts import run_demo


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _store(tmp_path, clock, ttl=60.0):
    store = EngineStore(str(tmp_path / "store.db"), session_ttl_seconds=ttl, clock=clock)
    seed_store(store.commerce)
    return store


def test_a_session_idle_past_its_ttl_is_no_longer_bound(tmp_path):
    clock = Clock()
    store = _store(tmp_path, clock)
    store.bind("s-1", "cust-1", "customer")
    clock.now += 61
    with pytest.raises(KeyError):
        store.binding("s-1")


def test_using_a_session_keeps_it_alive(tmp_path):
    clock = Clock()
    store = _store(tmp_path, clock)
    store.bind("s-1", "cust-1", "customer")
    for _ in range(5):
        clock.now += 40
        assert store.binding("s-1").subject_id == "cust-1"


def test_a_store_with_no_ttl_never_expires_a_session(tmp_path):
    """The MCP servers bind one session at start-up and hold it for the process's life."""
    clock = Clock()
    store = _store(tmp_path, clock, ttl=None)
    store.bind("mcp", "user:acme-operator", "operator")
    clock.now += 10**9
    assert store.binding("mcp").kind == "operator"


def test_binding_a_new_session_sweeps_the_expired_ones(tmp_path):
    clock = Clock()
    store = _store(tmp_path, clock)
    dropped = []
    store.on_unbind(dropped.append)
    for i in range(20):
        store.bind(f"s-{i}", "cust-1", "customer")
    clock.now += 61
    store.bind("fresh", "cust-1", "customer")
    assert sorted(dropped) == sorted(f"s-{i}" for i in range(20))
    assert store.binding("fresh").session_id == "fresh"


async def test_an_expired_session_takes_its_cart_mapping_with_it(tmp_path):
    clock = Clock()
    store = _store(tmp_path, clock)
    storefront = EngineStorefront(store)
    customer = store.commerce.customers.get_by_email("rowan@example.invalid")
    store.bind("s-1", customer.id, "customer")
    await storefront.add_to_cart(
        ShoppingSessionContext(session_id="s-1", user_id=customer.id), "TENT-RIDGE-GRN", 1
    )
    assert storefront.session_cart_id("s-1") is not None

    clock.now += 61
    store.bind("s-2", customer.id, "customer")

    assert storefront.session_cart_id("s-1") is None


async def test_locks_do_not_outlive_their_use(store):
    for i in range(50):
        await store.write(f"session-{i}", lambda c: None)
        async with store.exclusive(f"apply:chg-{i}"):
            pass
    gc.collect()
    assert len(store._locks) == 0


async def test_a_lock_in_use_is_the_same_lock_for_every_caller(store):
    first = store.lock("k")
    async with first:
        assert store.lock("k") is first


def test_an_expired_session_is_a_401_at_the_host(tmp_path):
    clock = Clock()
    app = create_app(str(tmp_path / "store.db"), session_ttl_seconds=60.0, clock=clock)
    c = TestClient(app)
    headers = {"X-Session-Id": c.post("/shopping/session").json()["session_id"]}
    assert c.get("/shopping/cart", headers=headers).status_code == 200
    clock.now += 61
    assert c.get("/shopping/cart", headers=headers).status_code == 401


def test_the_demo_host_listens_on_loopback_unless_told_otherwise():
    assert run_demo.parse_args([]).host == "127.0.0.1"
    assert run_demo.parse_args(["--host", "0.0.0.0"]).host == "0.0.0.0"
