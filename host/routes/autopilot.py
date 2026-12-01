"""The autopilot's operator surface: what it is doing, run it now, pause and resume it.

Absent (404) unless the deployment has a policy file. Reading the status needs a
merchant session; running, pausing and resuming also need the ``merchant_admin`` role
or the ``autopilot:manage`` scope in JWT mode. ``docs/autopilot.md``."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Header, HTTPException, Request

from ..context import HostContext


def build_router(ctx: HostContext) -> APIRouter:
    router = APIRouter()
    autopilot = ctx.autopilot

    def _require_enabled() -> None:
        if not autopilot.enabled:
            raise HTTPException(status_code=404, detail="autopilot is not configured")

    @router.get("/merchant/autopilot")
    async def autopilot_status(x_session_id: str | None = Header(default=None)) -> dict[str, Any]:
        _require_enabled()
        ctx.bound_merchant_context(x_session_id)
        return autopilot.status()

    @router.post("/merchant/autopilot/run")
    async def autopilot_run(
        http_request: Request, x_session_id: str | None = Header(default=None)
    ) -> dict[str, Any]:
        """One run now. Paused or already running is an answer, not an error."""
        _require_enabled()
        ctx.bound_merchant_context(x_session_id)
        ctx.require_autopilot_operator(http_request)
        result = await autopilot.run_once()
        return result.model_dump(mode="json")

    @router.post("/merchant/autopilot/pause")
    async def autopilot_pause(
        http_request: Request, x_session_id: str | None = Header(default=None)
    ) -> dict[str, Any]:
        _require_enabled()
        session = ctx.bound_merchant_context(x_session_id)
        ctx.require_autopilot_operator(http_request)
        autopilot.pause(session.operator)
        return autopilot.status()

    @router.post("/merchant/autopilot/resume")
    async def autopilot_resume(
        http_request: Request, x_session_id: str | None = Header(default=None)
    ) -> dict[str, Any]:
        _require_enabled()
        session = ctx.bound_merchant_context(x_session_id)
        ctx.require_autopilot_operator(http_request)
        autopilot.resume(session.operator)
        return autopilot.status()

    return router
