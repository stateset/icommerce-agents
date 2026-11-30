from engine_backend.content import find_disclosure, find_policies, seed_content


async def test_policies_are_searchable(store):
    seed_content(store.commerce)
    hits = await find_policies(store, "return")
    assert hits and "return" in hits[0].title.lower()
    assert await find_policies(store, "cryptocurrency") == []


async def test_a_disclosure_is_server_authored(store):
    seed_content(store.commerce)
    disclosure = await find_disclosure(store, "TENT-RIDGE-GRN")
    assert disclosure is not None
    assert disclosure.rows


async def test_a_running_host_has_the_stores_policies(engine_db):
    """The shopping agent's `search_policies` reads these. They have to be there in a
    store the host opened, not only in one a test seeded by hand."""
    from host.app import create_app

    store = create_app(engine_db("store.db")).state.context.store

    assert [policy.title for policy in await find_policies(store, "returns")]
    assert await find_disclosure(store, "TENT-RIDGE-GRN") is not None
