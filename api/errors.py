"""Standardized API error envelope and exception handlers.

Every error response has the shape::

    {
      "error": {
        "code": "machine_readable_code",
        "message": "human readable message",
        "details": null | {...} | [...],
        "request_id": "...",
        "workflow_run_id": null | "..."
      }
    }

HTTP status codes are preserved. Internal exception text is never exposed to
clients; unhandled failures return a generic message while the server logs the
failure with the request correlation ID.
"""

from __future__ import annotations

import logging
from http import HTTPStatus
from typing import Any
from uuid import uuid4

from fastapi import HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from Config.settings import get_settings
from middleware.logging import get_request_id

logger = logging.getLogger("chemstudio.errors")

_STATUS_CODES: dict[int, str] = {
    400: "bad_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    406: "not_acceptable",
    408: "request_timeout",
    409: "conflict",
    410: "gone",
    413: "payload_too_large",
    415: "unsupported_media_type",
    422: "validation_error",
    429: "rate_limited",
    500: "internal_error",
    501: "not_implemented",
    502: "bad_gateway",
    503: "service_unavailable",
    504: "request_timeout",
}

_DEFAULT_MESSAGES: dict[str, str] = {
    "bad_request": "Bad request.",
    "unauthorized": "Authentication is required.",
    "forbidden": "You do not have permission to perform this action.",
    "not_found": "Resource not found.",
    "method_not_allowed": "Method not allowed.",
    "not_acceptable": "Not acceptable.",
    "request_timeout": "Request timed out.",
    "conflict": "Request conflicts with the current resource state.",
    "gone": "Resource is no longer available.",
    "payload_too_large": "Request payload is too large.",
    "unsupported_media_type": "Unsupported media type.",
    "validation_error": "Request validation failed.",
    "rate_limited": "Too many requests. Try again later.",
    "internal_error": "An internal error occurred.",
    "not_implemented": "Not implemented.",
    "bad_gateway": "Upstream service returned an invalid response.",
    "service_unavailable": "Service is temporarily unavailable.",
}


class APIError(HTTPException):
    """HTTPException carrying a stable machine-readable error code."""

    def __init__(
        self,
        *,
        status_code: int,
        code: str,
        message: str,
        details: Any = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(
            status_code=status_code,
            detail=message,
            headers=headers,
        )
        self.code = code
        self.message = message
        self.details = details


def error_code_for_status(status_code: int) -> str:
    return _STATUS_CODES.get(status_code, f"http_{status_code}")


def default_error_message(status_code: int) -> str:
    code = error_code_for_status(status_code)
    if code in _DEFAULT_MESSAGES:
        return _DEFAULT_MESSAGES[code]
    try:
        return HTTPStatus(status_code).phrase
    except ValueError:
        return "Request failed."


def error_payload(
    *,
    code: str,
    message: str,
    details: Any = None,
    request_id: str | None = None,
    workflow_run_id: str | None = None,
) -> dict[str, Any]:
    return {
        "error": {
            "code": code,
            "message": message,
            "details": details,
            "request_id": request_id,
            "workflow_run_id": workflow_run_id,
        }
    }


def request_id_from_request(request: Request) -> str:
    state_value = getattr(request.state, "request_id", None)
    if isinstance(state_value, str) and state_value:
        return state_value
    context_value = get_request_id()
    if context_value:
        return context_value
    return uuid4().hex


def workflow_run_id_from_request(request: Request) -> str | None:
    value = getattr(request.state, "workflow_run_id", None)
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _cors_headers(request: Request) -> dict[str, str]:
    """CORS headers for responses generated outside the CORS middleware."""
    origin = request.headers.get("origin")
    if not origin:
        return {}
    configured = [
        item.strip()
        for item in get_settings().cors_origins.split(",")
        if item.strip() and item.strip() != "*"
    ]
    if origin in configured:
        return {
            "Access-Control-Allow-Origin": origin,
            "Vary": "Origin",
        }
    return {}


def error_response(
    *,
    request: Request,
    status_code: int,
    code: str,
    message: str,
    details: Any = None,
    headers: dict[str, str] | None = None,
    include_correlation_headers: bool = False,
) -> JSONResponse:
    request_id = request_id_from_request(request)
    workflow_run_id = workflow_run_id_from_request(request)
    response_headers = dict(headers or {})
    if include_correlation_headers:
        response_headers.setdefault("X-Request-ID", request_id)
        for key, value in _cors_headers(request).items():
            response_headers.setdefault(key, value)
    return JSONResponse(
        status_code=status_code,
        content=error_payload(
            code=code,
            message=message,
            details=details,
            request_id=request_id,
            workflow_run_id=workflow_run_id,
        ),
        headers=response_headers or None,
    )


async def http_exception_handler(
    request: Request,
    exc: StarletteHTTPException,
) -> JSONResponse:
    status_code = int(exc.status_code)
    code = error_code_for_status(status_code)
    details: Any = None
    message: str | None = None

    if isinstance(exc, APIError):
        code = exc.code
        message = exc.message
        details = exc.details
    elif isinstance(exc.detail, dict):
        raw_detail = exc.detail
        if isinstance(raw_detail.get("code"), str) and raw_detail["code"]:
            code = raw_detail["code"]
        if isinstance(raw_detail.get("message"), str):
            message = raw_detail["message"]
        details = raw_detail.get("details")
    elif isinstance(exc.detail, str) and exc.detail.strip():
        message = exc.detail

    if message is None:
        message = default_error_message(status_code)
    if status_code == 500 and not isinstance(exc, APIError):
        # Never leak arbitrary internal detail through a plain 500.
        message = _DEFAULT_MESSAGES["internal_error"]

    return error_response(
        request=request,
        status_code=status_code,
        code=code,
        message=message,
        details=details,
        headers=dict(exc.headers or {}),
    )


async def request_validation_exception_handler(
    request: Request,
    exc: RequestValidationError,
) -> JSONResponse:
    details = []
    for error in exc.errors():
        location = [
            str(part) for part in error.get("loc", ())
            if part not in ("body", "query", "path", "header")
        ]
        details.append(
            {
                "field": ".".join(location) or None,
                "message": str(error.get("msg", "Invalid value.")),
                "type": str(error.get("type", "value_error")),
            }
        )
    return error_response(
        request=request,
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        code="validation_error",
        message="Request validation failed.",
        details=details,
    )


async def unhandled_exception_handler(
    request: Request,
    exc: Exception,
) -> JSONResponse:
    logger.exception(
        "unhandled_exception",
        extra={
            "error_type": type(exc).__name__,
            "detail": "unhandled_exception",
            "method": request.method,
            "path": request.url.path,
        },
    )
    return error_response(
        request=request,
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        code="internal_error",
        message=_DEFAULT_MESSAGES["internal_error"],
        details=None,
        include_correlation_headers=True,
    )


def register_exception_handlers(app) -> None:
    app.add_exception_handler(
        StarletteHTTPException, http_exception_handler
    )
    app.add_exception_handler(
        RequestValidationError, request_validation_exception_handler
    )
    app.add_exception_handler(Exception, unhandled_exception_handler)


_OPENAPI_ERROR_DESCRIPTIONS: dict[str, str] = {
    "400": "Bad Request",
    "401": "Unauthorized",
    "403": "Forbidden",
    "404": "Not Found",
    "405": "Method Not Allowed",
    "409": "Conflict",
    "413": "Payload Too Large",
    "415": "Unsupported Media Type",
    "422": "Validation Error",
    "429": "Too Many Requests",
    "500": "Internal Server Error",
    "502": "Bad Gateway",
    "503": "Service Unavailable",
    "504": "Gateway Timeout",
}


def configure_openapi_error_responses(app) -> None:
    """Document the standardized error envelope in the generated OpenAPI."""
    from fastapi.openapi.utils import get_openapi

    from schemas.response import ErrorEnvelope

    base_openapi = app.openapi

    def custom_openapi():
        schema = base_openapi()
        components = schema.setdefault("components", {})
        schemas = components.setdefault("schemas", {})
        envelope = ErrorEnvelope.model_json_schema(
            ref_template="#/components/schemas/{model}"
        )
        for name, definition in (envelope.pop("$defs", {}) or {}).items():
            schemas.setdefault(name, definition)
        schemas["ErrorEnvelope"] = envelope

        error_response = {
            "description": "Error",
            "content": {
                "application/json": {
                    "schema": {
                        "$ref": "#/components/schemas/ErrorEnvelope"
                    }
                }
            },
        }
        for path, path_item in (schema.get("paths") or {}).items():
            # Readiness/liveness probes intentionally return service-specific
            # payloads (not the error envelope) with their 503 status.
            if path == "/health" or path.startswith("/health/"):
                continue
            for operation in path_item.values():
                if not isinstance(operation, dict):
                    continue
                responses = operation.setdefault("responses", {})
                for status_code, description in (
                    _OPENAPI_ERROR_DESCRIPTIONS.items()
                ):
                    responses[status_code] = {
                        "description": description,
                        "content": error_response["content"],
                    }
        app.openapi_schema = schema
        return schema

    app.openapi = custom_openapi
