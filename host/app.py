"""The FastAPI host: both commerce-agents roles behind HTTP, over one engine store.

This module wires one deployment together and nothing else. The rules the host exists
to enforce live with the routes that enforce them: ``host/shopping_routes.py`` (the
model never completes an order), ``host/merchant_routes.py`` (approval is the
operator's, and out of band), and ``host/deployment.py`` (identity is bound server-side
and read back from ``X-Session-Id``, never taken from a request body or a tool
argument).
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from merchant_agent.types import MerchantSessionState
from merchant_agent_runtime import MerchantAgent
from shopping_agent.types import ShoppingSessionState
from shopping_agent_runtime import ShoppingAgent

from engine_backend import SKILLS_DIR
from engine_backend.kernel import KernelClient
from engine_backend.merchant import EngineMerchant
from engine_backend.seed import seed_store
from engine_backend.store import EngineStore
from engine_backend.storefront import EngineStorefront

from . import merchant_routes, shopping_routes
from .anthropic_client import build_anthropic_client
from .deployment import Deployment
from .sessions import SessionRegistry

CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"

OPERATOR_TOKEN_ENV = "MERCHANT_OPERATOR_TOKEN"
DEFAULT_SESSION_TTL_SECONDS = 12 * 60 * 60


def create_app(
    db_path: str,
    *,
    operator_token: str | None = None,
    session_ttl_seconds: float | None = DEFAULT_SESSION_TTL_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> FastAPI:
    """Build one deployment: one engine store (seeded), both backends, one kernel
    client bound to the host-owned policy and principal files, and both agents.

    ``operator_token`` (or ``MERCHANT_OPERATOR_TOKEN`` in the environment) turns on the
    bearer check on ``POST /merchant/session``; without one the operator session is open
    to any caller. ``session_ttl_seconds`` is how long a session may sit idle before its
    binding, cart mapping and transcript are dropped."""
    store = EngineStore(db_path, session_ttl_seconds=session_ttl_seconds, clock=clock)
    seed_store(store.commerce)

    storefront = EngineStorefront(store)
    kernel = KernelClient(
        store, CONFIG_DIR / "kernel-policy.json", CONFIG_DIR / "kernel-principal.json"
    )
    merchant = EngineMerchant(store, kernel)

    anthropic_client = build_anthropic_client()
    deployment = Deployment(
        store=store,
        kernel=kernel,
        storefront=storefront,
        merchant=merchant,
        shopping_agent=ShoppingAgent(
            backend=storefront, skills_dir=SKILLS_DIR("shopping"), client=anthropic_client
        ),
        merchant_agent=MerchantAgent(
            backend=merchant, skills_dir=SKILLS_DIR("merchant"), client=anthropic_client
        ),
        shopping_sessions=SessionRegistry(ShoppingSessionState),
        merchant_sessions=SessionRegistry(MerchantSessionState),
        anthropic_client=anthropic_client,
        operator_token=operator_token or os.environ.get(OPERATOR_TOKEN_ENV) or None,
    )
    store.on_unbind(deployment.shopping_sessions.discard)
    store.on_unbind(deployment.merchant_sessions.discard)

    app = FastAPI(title="StateSet iCommerce agents host")

    # `web/storefront` (:3000) and `web/portal` (:3100) call this host from their own
    # origin -- there is no reverse proxy or Next.js rewrite in front of either -- so a
    # browser refuses to expose any response to their JS without this. No credentials
    # cross this boundary (identity is the unguessable `X-Session-Id` the host mints,
    # never a cookie), so an explicit, narrow origin list costs nothing. These two
    # hardcoded localhost origins are a demo convenience for this fixed local
    # deployment, not a pattern to carry into one with real origins or authentication
    # -- a deployed host needs its actual origin(s) configured, and `allow_credentials`
    # reconsidered the moment identity moves off `X-Session-Id`.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost:3000", "http://localhost:3100"],
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type", "X-Session-Id", "Authorization"],
    )

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/capabilities")
    async def capabilities() -> dict[str, str]:
        """What this deployment is configured with -- present or absent, never valid or
        invalid, since that would take a call to the provider. Not session-scoped: a
        browser needs this before it has a session, including to learn whether it must
        ask for an operator token first. Never echoes the key, the workspace id or the
        token; this route never touches any of their contents."""
        return {
            "assistant": "available" if anthropic_client is not None else "unconfigured",
            "operator_auth": "required" if deployment.operator_token else "open",
        }

    app.include_router(shopping_routes.build_router(deployment))
    app.include_router(merchant_routes.build_router(deployment))
    return app


__all__ = ["create_app"]
