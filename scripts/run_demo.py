#!/usr/bin/env python3
"""Run the reference demo: the FastAPI host on :8000, and with ``--web`` the two Next.js
web apps (``web/storefront`` on :3000, ``web/portal`` on :3100) alongside it. Each port
can be moved with a flag or an environment variable; see ``--help``. ``--web`` degrades to a
warning rather than crashing if a web app's ``package.json`` is missing.

``--tour`` runs ``scripts/tour.py`` against this same running host over HTTP
(``run_tour(..., base_url=...)``), once the host answers on :8000, so the store has a
placed order and both evidence kinds in it before you open a browser -- no API key
needed. In this ``base_url`` mode the shopping calls (session, cart, checkout,
orders) go to the running host over real HTTP instead of a second in-process
``TestClient`` app; the merchant section still opens a second, pinned ``EngineStore``
handle on ``--db``'s file, concurrently with the host's own -- safe because of that
pin. See ``scripts/tour.py``'s docstring for the full shape of that distinction.
"""

from __future__ import annotations

import argparse
import os
import socket
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

import httpx

REPO_ROOT = Path(__file__).resolve().parent.parent
STOREFRONT_WEB = REPO_ROOT / "web" / "storefront"
MERCHANT_WEB = REPO_ROOT / "web" / "portal"


def _run_web_app(path: Path, port: int, env: Mapping[str, str]) -> subprocess.Popen | None:
    if not (path / "package.json").exists():
        print(f"warning: {path} has no package.json yet; skipping its dev server")
        return None
    return subprocess.Popen(
        ["npm", "run", "dev", "--", "--port", str(port)], cwd=path, env=dict(env)
    )


def _wait_for_host(base_url: str, timeout: float = 30.0) -> bool:
    """Poll ``GET /capabilities`` until the host answers or ``timeout`` elapses."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if httpx.get(f"{base_url}/capabilities", timeout=1.0).is_success:
                return True
        except httpx.HTTPError:
            pass
        time.sleep(0.5)
    return False


def _port(value: str) -> int:
    try:
        port = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{value!r} is not a port number") from None
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError(f"{port} is not between 1 and 65535")
    return port


@dataclass(frozen=True)
class DemoPlan:
    """Everything ``main`` is about to start, decided before anything is started."""

    web: bool
    tour: bool
    db: str
    host_port: int
    storefront_port: int
    portal_port: int
    host_env: dict[str, str]
    web_env: dict[str, str]
    notes: tuple[str, ...] = ()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.host_port}"


def plan(argv: Sequence[str] | None, environ: Mapping[str, str]) -> DemoPlan:
    """Parse ``argv`` over ``environ`` into what to run and how its parts find each other.

    The host only accepts browser origins it has been told about, and each web app's
    server side calls the host at ``ICOMMERCE_API_URL``. Both default to the stock
    ports, so moving a port means telling the other side -- unless the caller already
    set that variable, in which case it is theirs.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--web", action="store_true", help="also start the storefront and merchant web apps"
    )
    parser.add_argument(
        "--tour",
        action="store_true",
        help=(
            "once the host is up, run scripts/tour.py against it over HTTP so the "
            "store has a placed order and both evidence kinds to look at"
        ),
    )
    parser.add_argument("--db", default=str(REPO_ROOT / "data" / "demo.db"))
    for flag, variable, default, what in (
        ("--host-port", "ICOMMERCE_HOST_PORT", "8000", "the host"),
        ("--storefront-port", "STOREFRONT_PORT", "3000", "the storefront"),
        ("--portal-port", "PORTAL_PORT", "3100", "the merchant portal"),
    ):
        parser.add_argument(
            flag,
            type=_port,
            default=environ.get(variable, default),
            help=f"port for {what} (default {default}, or ${variable})",
        )
    args = parser.parse_args(argv)
    # argparse applies `type` to string defaults, so an environment value is checked too.

    host_env = {"DEMO_DB_PATH": args.db}
    if "ICOMMERCE_ALLOWED_ORIGINS" not in environ:
        host_env["ICOMMERCE_ALLOWED_ORIGINS"] = ",".join(
            f"http://{name}:{port}"
            for port in (args.storefront_port, args.portal_port)
            for name in ("localhost", "127.0.0.1")
        )
    web_env: dict[str, str] = {}
    if "ICOMMERCE_API_URL" not in environ:
        web_env["ICOMMERCE_API_URL"] = f"http://127.0.0.1:{args.host_port}"
    notes = []
    tour = args.tour
    if tour and environ.get("ICOMMERCE_STORE_FILE", "").strip():
        # The tour buys and reprices ACME's SKUs; against another catalog it only fails.
        tour = False
        notes.append("skipping --tour: it is scripted for the ACME store, not ICOMMERCE_STORE_FILE")
    return DemoPlan(
        web=args.web,
        tour=tour,
        db=args.db,
        host_port=args.host_port,
        storefront_port=args.storefront_port,
        portal_port=args.portal_port,
        host_env=host_env,
        web_env=web_env,
        notes=tuple(notes),
    )


def ports_in_use(demo: DemoPlan) -> list[str]:
    """One line per port something else is already listening on, naming its flag."""
    wanted = [("the host", "--host-port", demo.host_port)]
    if demo.web:
        wanted += [
            ("the storefront", "--storefront-port", demo.storefront_port),
            ("the merchant portal", "--portal-port", demo.portal_port),
        ]
    problems = []
    for what, flag, port in wanted:
        with socket.socket() as probe:
            probe.settimeout(0.5)
            if probe.connect_ex(("127.0.0.1", port)) == 0:
                problems.append(f"port {port} is already in use; move {what} with {flag}")
    return problems


def main(argv: Sequence[str] | None = None) -> int:
    from host.logs import configure_logging

    demo = plan(argv, os.environ)
    problems = ports_in_use(demo)
    if problems:
        for problem in problems:
            print(f"error: {problem}", file=sys.stderr)
        return 2
    configure_logging()
    for note in demo.notes:
        print(f"note: {note}", flush=True)

    Path(demo.db).parent.mkdir(parents=True, exist_ok=True)

    processes: list[subprocess.Popen] = []
    if demo.web:
        web_env = os.environ | demo.web_env
        for path, port in (
            (STOREFRONT_WEB, demo.storefront_port),
            (MERCHANT_WEB, demo.portal_port),
        ):
            process = _run_web_app(path, port, web_env)
            if process is not None:
                processes.append(process)
        print(f"storefront: http://localhost:{demo.storefront_port}", flush=True)
        print(f"merchant portal: http://localhost:{demo.portal_port}", flush=True)
    print(f"host: {demo.base_url}", flush=True)

    host_process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "scripts.run_demo:build_app",
            "--factory",
            "--host",
            "0.0.0.0",
            "--port",
            str(demo.host_port),
            "--log-config",
            str(REPO_ROOT / "config" / "uvicorn-logging.json"),
        ],
        cwd=REPO_ROOT,
        env=os.environ | demo.host_env,
    )
    try:
        if demo.tour:
            if _wait_for_host(demo.base_url):
                from scripts.tour import main as tour_main

                tour_rc = tour_main(["--db", demo.db, "--base-url", demo.base_url])
                if tour_rc != 0:
                    print(f"warning: --tour exited {tour_rc}")
            else:
                print(f"warning: host never came up on :{demo.host_port}; skipping --tour")
        host_process.wait()
    except KeyboardInterrupt:
        pass
    finally:
        host_process.terminate()
        for process in processes:
            process.terminate()
    return 0


def build_app():
    """The uvicorn factory target: ``host.app.create_app`` over ``DEMO_DB_PATH``."""
    from host.app import create_app
    from host.logs import configure_logging

    configure_logging()
    db_path = os.environ.get("DEMO_DB_PATH", str(REPO_ROOT / "data" / "demo.db"))
    return create_app(db_path)


if __name__ == "__main__":
    raise SystemExit(main())
