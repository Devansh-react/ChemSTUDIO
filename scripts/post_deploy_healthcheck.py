"""Bounded post-deployment health checks for ChemStudio.

The script uses only the Python standard library so it can run from a small
CI job without installing application dependencies. It probes:

* ``GET /health/live`` - API-process liveness (never checks dependencies)
* ``GET /health`` - application/dependency readiness (API, database, model)
* ``GET /health/db`` - supplementary database/pgvector readiness details
* ``GET /openapi.json`` - the authenticated ``POST /predict`` endpoint exists

Failures are classified so operators can distinguish application
unavailability, database unavailability, ReactionT5v2 unavailability, and a
missing prediction endpoint. Failed attempts are retried with bounded
exponential backoff. Reports contain no credentials; userinfo, query strings,
and fragments are stripped from the configured base URL before any request or
report is produced.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib import error, request
from urllib.parse import urlsplit, urlunsplit

CATEGORY_APPLICATION = "application"
CATEGORY_DATABASE = "database"
CATEGORY_MODEL = "reaction_t5v2"
CATEGORY_PREDICTION_ENDPOINT = "prediction_endpoint"

DEFAULT_ATTEMPTS = 6
DEFAULT_INITIAL_DELAY = 2.0
DEFAULT_MAX_DELAY = 30.0
DEFAULT_BACKOFF_FACTOR = 2.0
DEFAULT_TIMEOUT = 10.0

# Health probe paths shared with deployment platform configuration docs.
LIVENESS_PATH = "/health/live"
READINESS_PATH = "/health"
DATABASE_DETAILS_PATH = "/health/db"
OPENAPI_PATH = "/openapi.json"


@dataclass(frozen=True)
class HttpResponse:
    """Minimal HTTP response used by the health probes."""

    status: int
    body: bytes = b""


class HttpGetError(RuntimeError):
    """Transport-level failure that prevented an HTTP response."""


HttpGet = Callable[[str, float], HttpResponse]
Sleeper = Callable[[float], None]


@dataclass
class AttemptCheck:
    ok: bool
    detail: str
    status: int | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "status": self.status,
            "detail": self.detail,
        }


@dataclass
class HealthCheckResult:
    ok: bool
    attempts: int
    max_attempts: int
    category: str | None
    detail: str | None
    delays: list[float] = field(default_factory=list)
    history: list[dict[str, Any]] = field(default_factory=list)
    base_url: str = ""
    checked_at: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "attempts": self.attempts,
            "max_attempts": self.max_attempts,
            "category": self.category,
            "detail": self.detail,
            "delays_seconds": self.delays,
            "base_url": self.base_url,
            "checked_at": self.checked_at,
            "history": self.history,
        }


def sanitize_url(raw_url: str) -> str:
    """Return a URL without credentials, query string, or fragment."""

    parts = urlsplit((raw_url or "").strip())
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise ValueError("base URL must be an http(s) URL with a host")
    try:
        port = parts.port
    except ValueError as exc:
        raise ValueError("base URL contains an invalid port") from exc

    host = parts.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{port}" if port is not None else host
    path = parts.path.rstrip("/")
    return urlunsplit((parts.scheme, netloc, path, "", ""))


def default_http_get(url: str, timeout: float) -> HttpResponse:
    req = request.Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": "chemstudio-post-deploy-healthcheck",
        },
        method="GET",
    )
    try:
        with request.urlopen(req, timeout=timeout) as response:
            return HttpResponse(int(response.status), response.read())
    except error.HTTPError as exc:
        try:
            body = exc.read() or b""
        finally:
            exc.close()
        return HttpResponse(int(exc.code), body)
    except Exception as exc:  # network errors, timeouts, invalid responses
        reason = getattr(exc, "reason", None) or str(exc)
        raise HttpGetError(f"{type(exc).__name__}: {reason}") from exc


def _decode_json(body: bytes) -> Mapping[str, Any] | None:
    try:
        decoded = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None
    return decoded if isinstance(decoded, dict) else None


def _probe_liveness(base_url: str, timeout: float, http_get: HttpGet) -> AttemptCheck:
    """Probe API-process liveness at GET /health/live."""

    try:
        response = http_get(f"{base_url}{LIVENESS_PATH}", timeout)
    except HttpGetError as exc:
        return AttemptCheck(
            False, f"API process liveness request failed: {exc}"
        )
    if response.status != 200:
        return AttemptCheck(
            False,
            "API process liveness returned a non-200 response.",
            response.status,
        )
    payload = _decode_json(response.body)
    if payload is None:
        return AttemptCheck(
            False,
            "API process liveness returned invalid JSON.",
            response.status,
        )
    if payload.get("status") != "ok" or payload.get("api") != "available":
        return AttemptCheck(
            False,
            "API process liveness payload is not healthy.",
            response.status,
        )
    return AttemptCheck(True, "API process is live.", response.status)


def _probe_database(base_url: str, timeout: float, http_get: HttpGet) -> AttemptCheck:
    """Probe supplementary database/pgvector details at GET /health/db."""

    try:
        response = http_get(f"{base_url}{DATABASE_DETAILS_PATH}", timeout)
    except HttpGetError as exc:
        return AttemptCheck(
            False,
            f"Database readiness details request failed: {exc}",
            None,
        )
    if response.status != 200:
        return AttemptCheck(
            False,
            "Database readiness details endpoint returned a non-200 response.",
            response.status,
        )
    payload = _decode_json(response.body)
    if payload is None:
        return AttemptCheck(
            False,
            "Database readiness details returned invalid JSON.",
            response.status,
        )
    if payload.get("available") is not True:
        return AttemptCheck(
            False,
            "Database is unavailable or pgvector readiness checks failed.",
            response.status,
        )
    return AttemptCheck(
        True, "Database and pgvector details are ready.", response.status
    )


def _probe_dependencies(
    base_url: str, timeout: float, http_get: HttpGet
) -> tuple[AttemptCheck, str | None]:
    """Probe application/dependency readiness at GET /health.

    Returns the readiness check, plus a more specific failure category.
    """

    try:
        response = http_get(f"{base_url}{READINESS_PATH}", timeout)
    except HttpGetError as exc:
        return (
            AttemptCheck(False, f"Readiness request failed: {exc}"),
            CATEGORY_APPLICATION,
        )
    payload = _decode_json(response.body)
    if payload is None:
        return (
            AttemptCheck(
                False,
                "Readiness check returned invalid JSON.",
                response.status,
            ),
            CATEGORY_APPLICATION,
        )

    if payload.get("api") != "available":
        return (
            AttemptCheck(
                False,
                "API reports itself unavailable in /health.",
                response.status,
            ),
            CATEGORY_APPLICATION,
        )
    if payload.get("database") != "available":
        return (
            AttemptCheck(
                False,
                "Database reports unavailable in /health.",
                response.status,
            ),
            CATEGORY_DATABASE,
        )

    model = payload.get("model")
    if not isinstance(model, Mapping):
        return (
            AttemptCheck(
                False,
                "Model status is missing from /health.",
                response.status,
            ),
            CATEGORY_MODEL,
        )
    if model.get("configured") is not True:
        return (
            AttemptCheck(
                False,
                "ReactionT5v2 endpoint is not configured.",
                response.status,
            ),
            CATEGORY_MODEL,
        )
    if model.get("available") is not True:
        return (
            AttemptCheck(
                False,
                "ReactionT5v2 health check failed.",
                response.status,
            ),
            CATEGORY_MODEL,
        )
    if response.status != 200:
        return (
            AttemptCheck(
                False,
                "Readiness check returned a non-200 response despite a "
                "healthy payload.",
                response.status,
            ),
            CATEGORY_APPLICATION,
        )
    return (
        AttemptCheck(True, "API, database, and ReactionT5v2 are ready.", response.status),
        None,
    )


def _probe_prediction_endpoint(
    base_url: str, timeout: float, http_get: HttpGet
) -> AttemptCheck:
    try:
        response = http_get(f"{base_url}{OPENAPI_PATH}", timeout)
    except HttpGetError as exc:
        return AttemptCheck(
            False, f"OpenAPI availability request failed: {exc}"
        )
    if response.status != 200:
        return AttemptCheck(
            False,
            "OpenAPI document returned a non-200 response.",
            response.status,
        )
    payload = _decode_json(response.body)
    if payload is None or not isinstance(payload.get("paths"), Mapping):
        return AttemptCheck(
            False,
            "OpenAPI document is invalid or has no paths.",
            response.status,
        )
    predict_path = payload["paths"].get("/predict")
    if not isinstance(predict_path, Mapping) or "post" not in predict_path:
        return AttemptCheck(
            False,
            "POST /predict is not registered in the OpenAPI document.",
            response.status,
        )
    return AttemptCheck(True, "POST /predict endpoint is available.", response.status)


def check_once(
    base_url: str, timeout: float, http_get: HttpGet = default_http_get
) -> tuple[bool, str | None, str, dict[str, dict[str, Any]]]:
    """Run one full check pass and return (ok, category, detail, checks)."""

    checks: dict[str, dict[str, Any]] = {}

    liveness = _probe_liveness(base_url, timeout, http_get)
    checks["liveness"] = liveness.as_dict()
    if not liveness.ok:
        return False, CATEGORY_APPLICATION, liveness.detail, checks

    # /health is the application/dependency readiness endpoint: it returns 503
    # unless the API, PostgreSQL, and ReactionT5v2 are all available.
    readiness, readiness_category = _probe_dependencies(
        base_url, timeout, http_get
    )
    checks["readiness"] = readiness.as_dict()
    if not readiness.ok:
        return (
            False,
            readiness_category or CATEGORY_APPLICATION,
            readiness.detail,
            checks,
        )

    # /health/db supplies additional PostgreSQL/pgvector/HNSW detail without
    # replacing the primary /health readiness gate.
    database = _probe_database(base_url, timeout, http_get)
    checks["database_readiness_details"] = database.as_dict()
    if not database.ok:
        return False, CATEGORY_DATABASE, database.detail, checks

    prediction = _probe_prediction_endpoint(base_url, timeout, http_get)
    checks["prediction_endpoint"] = prediction.as_dict()
    if not prediction.ok:
        return (
            False,
            CATEGORY_PREDICTION_ENDPOINT,
            prediction.detail,
            checks,
        )

    return True, None, "All post-deployment health checks passed.", checks


def run_health_checks(
    base_url: str,
    *,
    attempts: int = DEFAULT_ATTEMPTS,
    initial_delay: float = DEFAULT_INITIAL_DELAY,
    max_delay: float = DEFAULT_MAX_DELAY,
    backoff_factor: float = DEFAULT_BACKOFF_FACTOR,
    timeout: float = DEFAULT_TIMEOUT,
    http_get: HttpGet | None = None,
    sleep: Sleeper = time.sleep,
) -> HealthCheckResult:
    """Run bounded retries with exponential backoff."""

    if attempts < 1:
        raise ValueError("attempts must be at least 1")
    if timeout <= 0:
        raise ValueError("timeout must be greater than 0")
    if initial_delay < 0 or max_delay < 0:
        raise ValueError("retry delays must not be negative")
    if backoff_factor < 1:
        raise ValueError("backoff_factor must be at least 1")

    sanitized = sanitize_url(base_url)
    fetch = http_get or default_http_get
    checked_at = datetime.now(timezone.utc).isoformat()
    result = HealthCheckResult(
        ok=False,
        attempts=0,
        max_attempts=attempts,
        category=None,
        detail=None,
        base_url=sanitized,
        checked_at=checked_at,
    )

    for attempt in range(1, attempts + 1):
        result.attempts = attempt
        try:
            ok, category, detail, checks = check_once(
                sanitized, timeout, fetch
            )
        except Exception as exc:  # defensive: classification must never crash
            ok = False
            category = CATEGORY_APPLICATION
            detail = f"Unexpected health check error: {type(exc).__name__}"
            checks = {}
        entry = {
            "attempt": attempt,
            "ok": ok,
            "category": category,
            "detail": detail,
            "checks": checks,
        }
        result.history.append(entry)
        if ok:
            result.ok = True
            result.category = None
            result.detail = detail
            return result

        result.category = category
        result.detail = detail
        if attempt < attempts:
            delay = min(
                max_delay,
                initial_delay * (backoff_factor ** (attempt - 1)),
            )
            result.delays.append(delay)
            sleep(delay)

    return result


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base-url",
        default=os.getenv("DEPLOY_HEALTH_URL", ""),
        help="Deployed API base URL (defaults to DEPLOY_HEALTH_URL).",
    )
    parser.add_argument(
        "--attempts", type=int, default=DEFAULT_ATTEMPTS
    )
    parser.add_argument(
        "--initial-delay", type=float, default=DEFAULT_INITIAL_DELAY
    )
    parser.add_argument(
        "--max-delay", type=float, default=DEFAULT_MAX_DELAY
    )
    parser.add_argument(
        "--backoff-factor", type=float, default=DEFAULT_BACKOFF_FACTOR
    )
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    parser.add_argument(
        "--report",
        type=Path,
        default=Path("deploy-health-report.json"),
        help="Path to write the JSON health report.",
    )
    return parser


def main(
    argv: list[str] | None = None,
    *,
    http_get: HttpGet | None = None,
    sleep: Sleeper = time.sleep,
) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if not args.base_url:
        parser.error("--base-url or DEPLOY_HEALTH_URL is required")

    try:
        result = run_health_checks(
            args.base_url,
            attempts=args.attempts,
            initial_delay=args.initial_delay,
            max_delay=args.max_delay,
            backoff_factor=args.backoff_factor,
            timeout=args.timeout,
            http_get=http_get,
            sleep=sleep,
        )
    except ValueError as exc:
        print(f"Invalid health check configuration: {exc}", file=sys.stderr)
        return 1

    report = result.as_dict()
    try:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(
            json.dumps(report, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    except OSError as exc:
        print(f"Failed to write health report: {exc}", file=sys.stderr)
        return 1

    if result.ok:
        print(
            f"Post-deployment health checks passed after "
            f"{result.attempts} attempt(s): {result.base_url}"
        )
        return 0

    print(
        "::error::Post-deployment health check failed "
        f"(category={result.category}, attempts={result.attempts}/"
        f"{result.max_attempts}): {result.detail}",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
