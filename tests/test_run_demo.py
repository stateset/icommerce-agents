"""`scripts/run_demo.py` is the first command a newcomer runs. Its ports have to be
movable, the pieces have to be told about each other when they move, and a port that
is already taken has to be said plainly instead of surfacing as a stack trace from
whichever process lost the race."""

import socket

import pytest

from scripts import run_demo


def test_ports_default_to_the_documented_ones():
    plan = run_demo.plan([], {})

    assert (plan.host_port, plan.storefront_port, plan.portal_port) == (8000, 3000, 3100)


def test_ports_can_come_from_flags_or_from_the_environment():
    from_flags = run_demo.plan(
        ["--host-port", "8010", "--storefront-port", "3200", "--portal-port", "3300"], {}
    )
    from_env = run_demo.plan(
        [], {"ICOMMERCE_HOST_PORT": "8010", "STOREFRONT_PORT": "3200", "PORTAL_PORT": "3300"}
    )

    for plan in (from_flags, from_env):
        assert (plan.host_port, plan.storefront_port, plan.portal_port) == (8010, 3200, 3300)


def test_a_flag_wins_over_the_environment():
    plan = run_demo.plan(["--storefront-port", "3200"], {"STOREFRONT_PORT": "3999"})

    assert plan.storefront_port == 3200


def test_moved_ports_are_wired_through_to_the_host_and_the_web_apps():
    """The host only accepts browser origins it was told about, and each web app's
    server side has to know where the host went."""
    plan = run_demo.plan(
        ["--host-port", "8010", "--storefront-port", "3200", "--portal-port", "3300"], {}
    )

    assert plan.host_env["ICOMMERCE_ALLOWED_ORIGINS"].split(",") == [
        "http://localhost:3200",
        "http://127.0.0.1:3200",
        "http://localhost:3300",
        "http://127.0.0.1:3300",
    ]
    assert plan.web_env["ICOMMERCE_API_URL"] == "http://127.0.0.1:8010"


def test_explicit_wiring_in_the_environment_is_left_alone():
    plan = run_demo.plan(
        ["--storefront-port", "3200"],
        {
            "ICOMMERCE_ALLOWED_ORIGINS": "https://shop.example.com",
            "ICOMMERCE_API_URL": "https://api.example.com",
        },
    )

    assert "ICOMMERCE_ALLOWED_ORIGINS" not in plan.host_env
    assert "ICOMMERCE_API_URL" not in plan.web_env


def test_a_port_that_is_taken_is_named_with_the_flag_that_moves_it():
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        port = taken.getsockname()[1]
        plan = run_demo.plan(["--web", "--storefront-port", str(port)], {})

        problems = run_demo.ports_in_use(plan)

    assert problems == [
        f"port {port} is already in use; move the storefront with --storefront-port"
    ]


def test_web_ports_are_not_checked_when_the_web_apps_are_not_started():
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        plan = run_demo.plan(["--storefront-port", str(taken.getsockname()[1])], {})

        assert run_demo.ports_in_use(plan) == []


@pytest.mark.parametrize("value", ["0", "70000", "abc"])
def test_a_port_that_is_not_a_port_is_refused(value):
    with pytest.raises(SystemExit):
        run_demo.plan(["--host-port", value], {})


def test_the_tour_is_skipped_for_a_custom_store():
    """The tour is scripted against the ACME catalog's SKUs and seeded orders."""
    plan = run_demo.plan(["--tour"], {"ICOMMERCE_STORE_FILE": "/somewhere/store.json"})

    assert plan.tour is False
    assert "ICOMMERCE_STORE_FILE" in plan.notes[0]
    assert run_demo.plan(["--tour"], {}).tour is True
