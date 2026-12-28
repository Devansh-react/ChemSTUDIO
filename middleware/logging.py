"""Structured logging, request correlation IDs, and access logging."""

from __future__ import annotations

import json
import logging
import re
import time
from contextvars import ContextVar
from datetime import datetime, timezone
from uuid import uuid4

from starlette.types import ASGIApp, Receive, Scope, Send

from Config.settings import get_settings
from utils.metrics import metrics

request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)
_VALID_REQUEST_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


def get_request_id() -> str | None:
    return request_id_var.get()


class RequestContextFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = get_request_id() or "-"
        return True


class JsonFormatter(logging.Formatter):
    """Minimal structured formatter that never serializes request bodies."""

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "request_id": getattr(record, "request_id", None)
            or get_request_id()
            or "-",
        }
        for key in (
            "method",
            "path",
            "status_code",
            "duration_ms",
            "client_ip",
            "job_id",
            "worker",
            "chunk_count",
            "embedding_model",
            "retrieval_engine",
            "result_count",
            "outcome",
            "endpoint",
            "route",
            "candidate_count",
            "error_type",
            "detail",
        ):
            value = getattr(record, key, None)
            if value is not None:
                payload[key] = value
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


_PLAIN_FORMAT = (
    "%(asctime)s %(levelname)s %(name)s request_id=%(request_id)s %(message)s"
)


def configure_logging() -> None:
    """Install one stdout handler without duplicating pytest/uvicorn handlers."""
    settings = get_settings()
    root = logging.getLogger()
    level_name = (settings.log_level or "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)
    root.setLevel(level)

    if getattr(root, "_chemstudio_configured", False):
        return

    handler = logging.StreamHandler()
    handler.setLevel(level)
    handler.addFilter(RequestContextFilter())
    if (settings.log_format or "json").lower() == "json":
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(logging.Formatter(_PLAIN_FORMAT))
    root.addHandler(handler)
    root._chemstudio_configured = True  # type: ignore[attr-defined]


class RequestContextMiddleware:
    """Attach a request ID, emit one access log, and expose the ID in headers."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self.logger = logging.getLogger("chemstudio.request")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = dict(scope.get("headers") or [])
        supplied = headers.get(b"x-request-id", b"").decode(
            "latin-1", errors="ignore"
        )
        request_id = (
            supplied if _VALID_REQUEST_ID.match(supplied) else uuid4().hex
        )
        # Preserve the resolved ID on the ASGI scope state so exception
        # handlers running outside this middleware (unhandled 500s) can still
        # report the same request_id in the error envelope and header.
        scope.setdefault("state", {})
        scope["state"]["request_id"] = request_id
        token = request_id_var.set(request_id)
        started = time.perf_counter()
        status_code = 500
        response_started = False

        async def send_with_request_id(message):
            nonlocal status_code, response_started
            if message["type"] == "http.response.start":
                response_started = True
                status_code = int(message["status"])
                message.setdefault("headers", [])
                if not any(
                    key.lower() == b"x-request-id"
                    for key, _ in message["headers"]
                ):
                    message["headers"].append(
                        (b"x-request-id", request_id.encode("latin-1"))
                    )
            await send(message)

        client = scope.get("client")
        client_ip = client[0] if client else "-"
        path = scope.get("path", "")
        method = scope.get("method", "")
        try:
            await self.app(scope, receive, send_with_request_id)
        except Exception:
            self.logger.exception(
                "request_failed",
                extra={
                    "method": method,
                    "path": path,
                    "status_code": status_code,
                    "duration_ms": round(
                        (time.perf_counter() - started) * 1000, 2
                    ),
                    "client_ip": client_ip,
                },
            )
            raise
        finally:
            elapsed = time.perf_counter() - started
            metrics.increment(
                "api.requests",
                labels={"method": method, "status": str(status_code)},
            )
            metrics.observe(
                "api.request_latency_seconds",
                elapsed,
                labels={"method": method},
            )
            self.logger.info(
                "request_completed",
                extra={
                    "method": method,
                    "path": path,
                    "status_code": status_code,
                    "duration_ms": round(elapsed * 1000, 2),
                    "client_ip": client_ip,
                },
            )
            request_id_var.reset(token)
