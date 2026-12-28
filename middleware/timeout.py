"""ASGI request timeout guard."""

from __future__ import annotations

import asyncio
from uuid import uuid4

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from api.cors import cors_headers_for_origin
from api.errors import error_payload
from middleware.logging import get_request_id


class RequestTimeoutMiddleware:
    def __init__(self, app: ASGIApp, timeout_seconds: float = 120.0) -> None:
        self.app = app
        self.timeout_seconds = timeout_seconds

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        response_started = False

        async def guarded_send(message):
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await asyncio.wait_for(
                self.app(scope, receive, guarded_send),
                timeout=self.timeout_seconds,
            )
        except asyncio.TimeoutError:
            if not response_started:
                state = scope.get("state") or {}
                request_id = (
                    (
                        state.get("request_id")
                        if isinstance(state, dict)
                        else None
                    )
                    or get_request_id()
                    or uuid4().hex
                )
                workflow_run_id = (
                    state.get("workflow_run_id")
                    if isinstance(state, dict)
                    else None
                )
                raw_headers = dict(scope.get("headers") or [])
                origin = raw_headers.get(b"origin")
                origin_value = (
                    origin.decode("latin-1", errors="ignore")
                    if origin is not None
                    else None
                )
                headers = {
                    "X-Request-ID": request_id,
                    **cors_headers_for_origin(origin_value),
                }
                response = JSONResponse(
                    status_code=504,
                    content=error_payload(
                        code="request_timeout",
                        message="Request timed out.",
                        details=None,
                        request_id=request_id,
                        workflow_run_id=(
                            str(workflow_run_id)
                            if workflow_run_id is not None
                            else None
                        ),
                    ),
                    headers=headers,
                )
                await response(scope, receive, send)
