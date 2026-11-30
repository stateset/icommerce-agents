"""The merchant role's routes.

The rule this module exists to enforce: approval is the operator's, and it happens out
of band. Over HTTP, ``POST /merchant/changes/{id}/approve`` is the only route that
records one (the other surface is ``scripts/approve.py``, for the MCP path); the
operator comes from the session binding, never the request body, and an unknown change
id is a 404 before ``EngineMerchant.approve_async`` is ever called.
``POST /merchant/changes/{id}/apply`` applies nothing that has not been approved.

Who may *be* the operator is a separate question. With no operator token configured,
``POST /merchant/session`` hands the binding to whoever asks -- the demo default, and
safe only on loopback. With ``MERCHANT_OPERATOR_TOKEN`` set it requires that token as a
bearer credential. See ``docs/enforcement.md``.
"""

from __future__ import annotations

import secrets
from collections.abc import AsyncIterator
from decimal import Decimal, InvalidOperation
from typing import Any

from commerce_common.streaming import AgentEvent, to_sse
from fastapi import APIRouter, Header, HTTPException
from fastapi.responses import JSONResponse, StreamingResponse
from merchant_agent.changes import ChangeNotApplicable, GuardrailViolation
from merchant_agent.types import ChangeStatus, StagedChange
from pydantic import BaseModel

from engine_backend import money
from engine_backend.custom_objects import list_payloads
from engine_backend.kernel import approval_evidence
from engine_backend.staging import STAGED_TYPE, list_approvals, load_evidence
from engine_backend.staging import load as load_staged_change
from engine_backend.store import EngineStore

from .deployment import ChatTurnRequest, Deployment

_OPERATOR_ID = "user:acme-operator"


class RefundRequest(BaseModel):
    amount: str
    reason: str | None = None


# ``engine_backend.apply`` records one of two evidence shapes at apply time: a sealed
# kernel receipt id for a governed write, or an activity-log id for one it only logged.
# ``engine_backend.staging`` persists that as a structured ``Evidence`` list alongside
# the change, keyed by ``change_id`` -- never inferred from ``guardrail_notes`` prose, so
# a wording change to a note cannot make evidence disappear from the portal.
async def _with_change_evidence(store: EngineStore, event: AgentEvent) -> AgentEvent:
    if event.type != "change_update":
        return event
    change = dict(event.data.get("change") or {})
    # Two reasons to hand the event straight back. A change dict with no `change_id` is
    # nothing this can look up, and raising here would break the SSE stream mid-turn
    # rather than drop one field. And evidence only exists for an *applied* change --
    # `apply.apply_change` is what produces it -- so a staged or discarded change would
    # cost a database read per event to learn it has none.
    change_id = change.get("change_id")
    if change_id is None or change.get("status") != ChangeStatus.APPLIED.value:
        return event
    evidence = await load_evidence(store, change_id)
    change["evidence"] = [item.model_dump() for item in evidence]
    return AgentEvent(type=event.type, data={**event.data, "change": change})


def _refund_amount(raw: str) -> str:
    """``raw`` as the exact two-place amount to refund, or a 422. ``Decimal`` parses
    ``"NaN"`` and ``"Infinity"`` without complaint, so finiteness is checked rather than
    assumed, and positivity is checked after rounding -- ``0.001`` is not a refund."""
    try:
        amount = Decimal(raw.strip())
    except (InvalidOperation, ValueError) as error:
        raise HTTPException(status_code=422, detail=f"invalid refund amount: {raw!r}") from error
    if not amount.is_finite():
        raise HTTPException(status_code=422, detail=f"invalid refund amount: {raw!r}")
    exact = money.exact(amount)
    if Decimal(exact) <= 0:
        raise HTTPException(status_code=422, detail="refund amount must be positive")
    return exact


def _payment_or_none(commerce: Any, payment_id: str) -> Any:
    """One payment by id. The binding raises for an id that is not a UUID or is not
    there; both are "no such payment" to a caller."""
    try:
        return commerce.payments.get(payment_id)
    except (ValueError, RuntimeError):
        return None


def _has_operator_token(authorization: str | None, expected: str) -> bool:
    scheme, _, presented = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not presented:
        return False
    return secrets.compare_digest(presented.strip().encode(), expected.encode())


def build_router(d: Deployment) -> APIRouter:
    store, kernel, merchant = d.store, d.kernel, d.merchant
    merchant_agent, merchant_sessions = d.merchant_agent, d.merchant_sessions
    _bound_merchant_context = d.merchant_context
    router = APIRouter(prefix="")

    @router.post("/merchant/session")
    async def start_merchant_session(
        authorization: str | None = Header(default=None),
    ) -> dict[str, str]:
        if d.operator_token and not _has_operator_token(authorization, d.operator_token):
            raise HTTPException(
                status_code=401,
                detail="operator token required",
                headers={"WWW-Authenticate": "Bearer"},
            )
        session_id = secrets.token_urlsafe(24)
        store.bind(session_id, _OPERATOR_ID, "operator")
        merchant_sessions.start(session_id)
        return {"session_id": session_id}

    @router.post("/merchant/chat")
    async def merchant_chat(
        request: ChatTurnRequest, x_session_id: str | None = Header(default=None)
    ) -> StreamingResponse:
        session = _bound_merchant_context(x_session_id)
        chat = merchant_sessions.require(session.session_id)

        async def event_stream() -> AsyncIterator[str]:
            async with chat.turn_lock:
                # Sync persisted out-of-band operator approvals into the upstream
                # agent's session state so `check_apply_change` sees changes approved
                # via HTTP, CLI, or before a reload -- while unapproved changes remain
                # blocked by both the agent gate and `EngineMerchant.apply_change`.
                approvals = await list_approvals(store)
                chat.state.approved_change_ids.update(approvals.keys())
                chat.messages.append({"role": "user", "content": request.message})
                async for event in merchant_agent.stream_turn(chat.messages, session, chat.state):
                    yield to_sse(await _with_change_evidence(store, event))

        return StreamingResponse(event_stream(), media_type="text/event-stream")

    @router.post("/merchant/changes/{change_id}/approve")
    async def merchant_approve_change(
        change_id: str, x_session_id: str | None = Header(default=None)
    ) -> dict[str, Any]:
        """The operator's approval, and the only place it happens over HTTP. The
        operator comes from the session binding, never from the request body."""
        session = _bound_merchant_context(x_session_id)
        change = await load_staged_change(store, change_id)
        if change is None:
            raise HTTPException(status_code=404, detail=f"no change with id {change_id!r}")
        if change.status is not ChangeStatus.STAGED:
            # An already-applied or discarded change has nothing left to approve;
            # accepting one would put a live change id into `approved_ids`.
            raise HTTPException(
                status_code=409,
                detail=f"change {change_id} is {change.status.value}, not staged",
            )
        record = await merchant.approve_async(change_id, session.operator)
        merchant_sessions.require(session.session_id).state.approved_change_ids.add(change_id)
        return {
            "change_id": change_id,
            "approved_by": record.approved_by,
            "approved_at": record.approved_at.isoformat(),
        }

    @router.post("/merchant/changes/{change_id}/apply")
    async def merchant_apply_change(
        change_id: str, x_session_id: str | None = Header(default=None)
    ) -> dict[str, Any]:
        """Apply an already-approved staged change through the same ``EngineMerchant``
        gate and write dispatch used by chat tools. Refuses (409) if unapproved or no
        longer staged."""
        session = _bound_merchant_context(x_session_id)
        existing = await load_staged_change(store, change_id)
        if existing is None:
            raise HTTPException(status_code=404, detail=f"no change with id {change_id!r}")
        try:
            applied = await merchant.apply_change(session, change_id)
        except ChangeNotApplicable as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except GuardrailViolation as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        evidence = await load_evidence(store, change_id)
        payload = applied.model_dump(mode="json")
        payload["evidence"] = [item.model_dump() for item in evidence]
        payload["approved"] = True
        return {"change": payload}

    @router.post("/merchant/changes/{change_id}/discard")
    async def merchant_discard_change(
        change_id: str, x_session_id: str | None = Header(default=None)
    ) -> dict[str, Any]:
        """Discard a pending staged change without mutating live catalog state."""
        session = _bound_merchant_context(x_session_id)
        existing = await load_staged_change(store, change_id)
        if existing is None:
            raise HTTPException(status_code=404, detail=f"no change with id {change_id!r}")
        try:
            discarded = await merchant.discard_change(session, change_id)
        except ChangeNotApplicable as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        merchant_sessions.require(session.session_id).state.approved_change_ids.discard(change_id)
        return {"change": discarded.model_dump(mode="json")}

    @router.get("/merchant/changes")
    async def merchant_changes_read(
        x_session_id: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Pending and applied changes, each carrying its structured evidence -- a
        sealed kernel receipt id or an activity-log id, read straight from the
        persisted record, never inferred from ``guardrail_notes`` prose -- plus its
        persisted operator approval state. This is a read: it introduces no write."""
        _bound_merchant_context(x_session_id)
        records = await store.call(lambda c: list_payloads(c, STAGED_TYPE))
        approvals = await list_approvals(store)
        changes = []
        for record in records:
            change = StagedChange.model_validate(record)
            if change.status not in (ChangeStatus.STAGED, ChangeStatus.APPLIED):
                continue
            item = change.model_dump(mode="json")
            item["evidence"] = record.get("evidence") or []
            approval = approvals.get(change.change_id)
            item["approved"] = approval is not None
            item["approved_by"] = approval.approved_by if approval is not None else None
            item["approved_at"] = approval.approved_at.isoformat() if approval is not None else None
            changes.append(item)
        changes.sort(key=lambda item: item["created_at"])
        return {"changes": changes}

    @router.get("/merchant/payments")
    async def merchant_payments_read(
        x_session_id: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Captured payments in the store, surfaced for the portal's governed refund
        flow (`payments.create_refund`)."""
        _bound_merchant_context(x_session_id)

        def body(c: Any) -> list[dict[str, Any]]:
            orders_by_id = {o.id: o.order_number for o in c.orders.list()}
            rows = []
            for p in c.payments.list():
                rows.append(
                    {
                        "payment_id": p.id,
                        "payment_number": p.payment_number,
                        "order_id": p.order_id,
                        "order_number": orders_by_id.get(p.order_id),
                        "amount_exact": p.amount_exact,
                        "currency": p.currency,
                        "status": p.status,
                        "created_at": p.created_at,
                    }
                )
            rows.sort(key=lambda r: r["created_at"], reverse=True)
            return rows

        return {"payments": await store.call(body)}

    @router.post("/merchant/payments/{payment_id}/refund")
    async def merchant_refund_payment(
        payment_id: str,
        request: RefundRequest,
        x_session_id: str | None = Header(default=None),
    ) -> Any:
        """Issue a governed ``payments.create_refund`` command with host-built operator
        approval evidence. Returns HTTP 200 with the sealed receipt on success, or HTTP
        422 carrying the engine's own sealed refusal receipt (e.g.
        ``commerce.refund.exceeds_captured``) when the kernel refuses inside the
        transaction."""
        session = _bound_merchant_context(x_session_id)
        amount_exact = _refund_amount(request.amount)

        if await store.call(lambda c: _payment_or_none(c, payment_id)) is None:
            raise HTTPException(status_code=404, detail=f"no payment with id {payment_id!r}")

        run_id = secrets.token_hex(6)
        payload: dict[str, Any] = {"payment_id": payment_id, "amount": amount_exact}
        if request.reason:
            payload["reason"] = request.reason
        receipt = await kernel.execute(
            "payments.create_refund",
            payload,
            idempotency_key=f"refund-{payment_id}-{run_id}",
            approval=approval_evidence(
                f"appr-refund-{run_id}",
                session.operator,
                "payments.create_refund",
                store.store_id,
            ),
        )
        body = {
            "payment_id": payment_id,
            "amount_exact": amount_exact,
            "receipt": receipt.model_dump(mode="json"),
        }
        if not receipt.ok:
            return JSONResponse(status_code=422, content=body)
        return body

    return router
