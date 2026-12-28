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

from api.cors import cors_headers_for_origin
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
    return cors_headers_for_origin(request.headers.get("origin"))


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
    # Every error envelope must match its X-Request-ID header even when an
    # exception response is generated outside the request-context middleware.
    response_headers.setdefault("X-Request-ID", request_id)
    if include_correlation_headers:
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


_X_REQUEST_ID_HEADER = {
    "description": "Request correlation ID; matches error.request_id in error envelopes.",
    "schema": {"type": "string"},
}

_OPENAPI_SUCCESS_EXAMPLES: dict[tuple[str, str, str], dict[str, Any]] = {
    ("/predict", "post", "200"): {
        "success": True,
        "prediction": "CC=O",
        "confidence": 0.92,
        "mechanism": "Oxidation",
        "explanation": "Mock explanation report.",
        "verification": {
            "status": "verified",
            "results": {},
            "scores": {},
        },
        "metadata": {
            "workflow_run_id": "6b1f7d6e-7a0b-4c57-9f5a-8f0f5c8c9d10",
            "document_ids": [],
            "verification_status": "verified",
            "selection_metadata": {
                "selection_mode": "legacy_verification",
            },
        },
        "warnings": [],
    },
    ("/predictions", "get", "200"): {
        "items": [
            {
                "id": "9c2e4f6a-1b3d-4e5f-8a7b-0c1d2e3f4a5b",
                "workflow_run_id": "6b1f7d6e-7a0b-4c57-9f5a-8f0f5c8c9d10",
                "attempt_no": 2,
                "prediction": "CC=O",
                "confidence": None,
                "prediction_mechanism": "Oxidation",
                "verification_status": "verified",
                "model_name": "reactiont5v2",
                "model_version": "1.0",
                "created_at": "2026-12-28T00:00:00",
            }
        ],
        "total": 1,
        "limit": 50,
        "offset": 0,
        "has_more": False,
    },
    ("/predictions/{run_id}/{prediction_id}", "get", "200"): {
        "id": "9c2e4f6a-1b3d-4e5f-8a7b-0c1d2e3f4a5b",
        "workflow_run_id": "6b1f7d6e-7a0b-4c57-9f5a-8f0f5c8c9d10",
        "attempt_no": 2,
        "prediction": "CC=O",
        "confidence": None,
        "prediction_mechanism": "Oxidation",
        "verification_status": "verified",
        "model_name": "reactiont5v2",
        "model_version": "1.0",
        "created_at": "2026-12-28T00:00:00",
        "prediction_metadata": {
            "finalized": True,
            "verification_status": "verified",
            "selection_metadata": {
                "selection_mode": "product_ranking",
                "fallback_used": False,
            },
            "product_ranking": {"candidates": []},
            "verification_metadata": {"status": "verified"},
        },
        "validation_results": {"smiles_validation": True},
        "validation_score": 0.9,
        "warnings": [],
        "completed_at": "2026-12-28T00:00:01",
    },
    ("/feedback", "post", "201"): {
        "id": "5d0b8b9a-2c4e-4f6a-8b7c-1d2e3f4a5b6c",
        "workflow_run_id": "6b1f7d6e-7a0b-4c57-9f5a-8f0f5c8c9d10",
        "prediction_id": "9c2e4f6a-1b3d-4e5f-8a7b-0c1d2e3f4a5b",
        "reviewer_id": "3f9c1d2e-8a4b-4c6d-9e0f-123456789abc",
        "mode": "post_prediction",
        "decision": "modify",
        "comment": "Corrected oxidation product.",
        "edited_fields": {"prediction": "CCO"},
        "payload_snapshot": {
            "prediction_id": "9c2e4f6a-1b3d-4e5f-8a7b-0c1d2e3f4a5b",
            "prediction": "CC=O",
        },
        "created_at": "2026-12-28T00:00:00",
        "resolved_at": None,
    },
    ("/documents/upload", "post", "201"): {
        "document_id": "9f86d081884c7d659a2feaa0c55ad015",
        "db_document_id": "3f9c1d2e-8a4b-4c6d-9e0f-123456789abc",
        "checksum": "9f86d081884c7d659a2feaa0c55ad015",
        "filename": "paper.pdf",
        "size_bytes": 12345,
        "total_pages": 10,
        "chunks_created": 42,
        "status": "completed",
        "ingestion_status": "completed",
        "indexing_status": "indexed",
        "indexing_version": "v1",
        "reused": False,
        "repaired": False,
    },
    ("/documents", "get", "200"): {
        "items": [
            {
                "document_id": "3f9c1d2e-8a4b-4c6d-9e0f-123456789abc",
                "filename": "paper.pdf",
                "checksum": "9f86d081884c7d659a2feaa0c55ad015",
                "file_size_bytes": 12345,
                "total_pages": 10,
                "chunk_count": 42,
                "ingestion_status": "completed",
                "indexing_status": "indexed",
                "indexing_version": "v1",
                "deletion_status": "active",
                "created_at": "2026-12-28T00:00:00",
                "updated_at": "2026-12-28T00:00:00",
            }
        ],
        "total": 1,
        "limit": 50,
        "offset": 0,
    },
}


def _openapi_error_examples(
    path: str, status_code: str
) -> dict[str, dict[str, Any]]:
    code = error_code_for_status(int(status_code))
    message = default_error_message(int(status_code))
    details: Any = None
    if status_code == "422":
        details = [
            {
                "field": "reactants",
                "message": "Field required",
                "type": "missing",
            }
        ]
    examples = {
        "default": {
            "summary": code,
            "value": error_payload(
                code=code,
                message=message,
                details=details,
                request_id="client-correlation-id",
                workflow_run_id=None,
            ),
        }
    }
    if path == "/predict" and status_code == "400":
        examples["invalid_idempotency_key"] = {
            "summary": "invalid_idempotency_key",
            "value": error_payload(
                code="invalid_idempotency_key",
                message="Idempotency-Key header must not be empty.",
                details=None,
                request_id="client-correlation-id",
                workflow_run_id=None,
            ),
        }
    if path == "/predict" and status_code == "409":
        examples["idempotency_key_conflict"] = {
            "summary": "idempotency_key_conflict",
            "value": error_payload(
                code="idempotency_key_conflict",
                message=(
                    "Idempotency-Key was already used with a different "
                    "request payload."
                ),
                details=None,
                request_id="client-correlation-id",
                workflow_run_id=None,
            ),
        }
        examples["idempotency_request_in_progress"] = {
            "summary": "idempotency_request_in_progress",
            "value": error_payload(
                code="idempotency_request_in_progress",
                message=(
                    "A request with this Idempotency-Key is currently being "
                    "processed."
                ),
                details=None,
                request_id="client-correlation-id",
                workflow_run_id=None,
            ),
        }
    if path == "/feedback" and status_code == "400":
        examples["invalid_smiles"] = {
            "summary": "invalid_smiles",
            "value": error_payload(
                code="invalid_smiles",
                message="Corrected prediction must be a valid SMILES string.",
                details={
                    "field": "edited_fields.prediction",
                    "errors": ["Invalid SMILES syntax."],
                },
                request_id="client-correlation-id",
                workflow_run_id=None,
            ),
        }
    return examples


def configure_openapi_error_responses(app) -> None:
    """Document the standardized error envelope in the generated OpenAPI."""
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

        for path, path_item in (schema.get("paths") or {}).items():
            # Readiness/liveness probes intentionally return service-specific
            # payloads (not the error envelope) with their 503 status.
            is_health = path == "/health" or path.startswith("/health/")
            for method, operation in path_item.items():
                if not isinstance(operation, dict):
                    continue
                responses = operation.setdefault("responses", {})
                for status_code, response in responses.items():
                    if not str(status_code).startswith("2"):
                        continue
                    if not isinstance(response, dict):
                        continue
                    headers = response.setdefault("headers", {})
                    headers.setdefault("X-Request-ID", _X_REQUEST_ID_HEADER)
                    if path == "/predict" and method == "post" and str(status_code) == "200":
                        headers.setdefault(
                            "Idempotency-Replayed",
                            {
                                "description": (
                                    "Present with value true when the stored "
                                    "completed response was replayed."
                                ),
                                "schema": {"type": "string", "enum": ["true"]},
                            },
                        )
                    example_key = (path, method, str(status_code))
                    example = _OPENAPI_SUCCESS_EXAMPLES.get(example_key)
                    if example is not None:
                        media = response.setdefault("content", {}).setdefault(
                            "application/json", {}
                        )
                        media.setdefault(
                            "examples",
                            {
                                "example": {
                                    "summary": "Example response",
                                    "value": example,
                                }
                            },
                        )
                if is_health:
                    continue
                for status_code, description in (
                    _OPENAPI_ERROR_DESCRIPTIONS.items()
                ):
                    headers = {"X-Request-ID": _X_REQUEST_ID_HEADER}
                    if status_code == "429":
                        headers["Retry-After"] = {
                            "description": "Seconds to wait before retrying.",
                            "schema": {"type": "integer", "minimum": 1},
                        }
                    responses[status_code] = {
                        "description": description,
                        "headers": headers,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "$ref": "#/components/schemas/ErrorEnvelope"
                                },
                                "examples": _openapi_error_examples(
                                    path, status_code
                                ),
                            }
                        },
                    }
        app.openapi_schema = schema
        return schema

    app.openapi = custom_openapi
