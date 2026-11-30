"""What one running host is made of, and how a request is tied to a principal.

``host.app.create_app`` builds one :class:`Deployment` and hands it to each role's
router (``host.shopping_routes``, ``host.merchant_routes``). Identity is never a tool
argument and never a request body field: a ``POST .../session`` route mints an
unguessable id, binds it to a principal in the engine store, and returns only the id;
every other route reads it back from ``X-Session-Id`` through the two ``*_context``
methods here.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException
from merchant_agent.types import MerchantSessionContext, MerchantSessionState
from merchant_agent_runtime import MerchantAgent
from pydantic import BaseModel
from shopping_agent.types import ShoppingSessionContext, ShoppingSessionState
from shopping_agent_runtime import ShoppingAgent

from engine_backend.kernel import KernelClient
from engine_backend.merchant import EngineMerchant
from engine_backend.store import EngineStore, PrincipalBinding
from engine_backend.storefront import EngineStorefront

from .sessions import SessionRegistry


class ChatTurnRequest(BaseModel):
    message: str


@dataclass
class Deployment:
    store: EngineStore
    kernel: KernelClient
    storefront: EngineStorefront
    merchant: EngineMerchant
    shopping_agent: ShoppingAgent
    merchant_agent: MerchantAgent
    shopping_sessions: SessionRegistry[ShoppingSessionState]
    merchant_sessions: SessionRegistry[MerchantSessionState]
    anthropic_client: Any
    operator_token: str | None
    """When set, ``POST /merchant/session`` requires it as a bearer token. ``None``
    leaves the operator session open to any caller -- the demo default."""

    def _binding(self, x_session_id: str | None) -> PrincipalBinding:
        if not x_session_id:
            raise HTTPException(status_code=401, detail="missing X-Session-Id")
        try:
            # Unknown and expired look the same from here, and to the caller.
            return self.store.binding(x_session_id)
        except KeyError as error:
            raise HTTPException(status_code=401, detail="unknown session") from error

    def shopping_context(self, x_session_id: str | None) -> ShoppingSessionContext:
        binding = self._binding(x_session_id)
        if binding.kind != "customer":
            raise HTTPException(status_code=401, detail="not a shopping session")
        return ShoppingSessionContext(session_id=binding.session_id, user_id=binding.subject_id)

    def merchant_context(self, x_session_id: str | None) -> MerchantSessionContext:
        binding = self._binding(x_session_id)
        if binding.kind != "operator":
            raise HTTPException(status_code=401, detail="not a merchant session")
        return MerchantSessionContext(
            session_id=binding.session_id,
            merchant_id=self.store.store_id,
            operator=binding.subject_id,
        )
