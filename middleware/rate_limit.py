"""Security rate limiting and login lockout.

The public functions keep their original names. Storage is selected from
configuration:

- ``memory``: the original per-process sliding window.
- ``redis``: a shared sliding window and login lockout for multi-worker deployments.
- ``auto``: Redis when ``REDIS_URL`` is configured, otherwise memory.

On Redis transport failure the default ``fallback`` mode continues enforcing
limits in the local process. ``closed`` mode rejects protected requests with 503
until Redis recovers. Neither mode silently removes protection.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict, deque
from ipaddress import ip_address
from typing import Deque

from fastapi import HTTPException, status
from starlette.requests import Request

from Config.settings import get_settings
from middleware.rate_limit_store import (
    MemoryRateLimitStore,
    RateLimitStore,
    RedisError,
    RedisRateLimitStore,
)


logger = logging.getLogger(__name__)

_fallback_store = MemoryRateLimitStore()
_store: RateLimitStore | None = None
_store_signature: tuple[str, str | None, str] | None = None


def _candidate_address(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",", 1)[0].strip()
    return request.client.host if request.client else ""


def client_ip(request: Request) -> str | None:
    """Return a validated IP address for audit/security records."""
    candidate = _candidate_address(request)
    if not candidate:
        return None
    try:
        return str(ip_address(candidate))
    except ValueError:
        return None


def client_identity(request: Request) -> str:
    """Stable rate-limit identity; falls back when the client has no IP."""
    return client_ip(request) or "unknown"


def _get_store() -> RateLimitStore:
    global _store, _store_signature

    settings = get_settings()
    backend = (settings.rate_limit_backend or "auto").strip().lower()
    url = (settings.redis_url or "").strip() or None
    signature = (backend, url, settings.rate_limit_redis_prefix)
    if _store is not None and _store_signature == signature:
        return _store

    # A changed configuration invalidates the old client. The old connection is
    # closed asynchronously at shutdown/reset; replacing it here is safe.
    if backend == "memory":
        _store = MemoryRateLimitStore()
    elif backend == "redis":
        if not url:
            logger.warning(
                "rate_limit_redis_without_url; using in-process limiter"
            )
            _store = MemoryRateLimitStore()
        else:
            _store = RedisRateLimitStore(
                url, prefix=settings.rate_limit_redis_prefix
            )
    elif backend == "auto":
        if url:
            _store = RedisRateLimitStore(
                url, prefix=settings.rate_limit_redis_prefix
            )
        else:
            _store = MemoryRateLimitStore()
    else:
        logger.warning("unknown_rate_limit_backend backend=%s", backend)
        _store = MemoryRateLimitStore()
    _store_signature = signature
    return _store


async def _execute(operation):
    """Run a store operation, applying the configured Redis failure policy."""
    store = _get_store()
    try:
        return await operation(store)
    except (RedisError, OSError, ConnectionError, asyncio.TimeoutError) as error:
        if not isinstance(store, RedisRateLimitStore):
            raise
        settings = get_settings()
        mode = (settings.rate_limit_redis_failure_mode or "fallback").lower()
        logger.warning(
            "rate_limit_redis_unavailable mode=%s error=%s",
            mode,
            type(error).__name__,
        )
        if mode == "closed":
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Rate limiting is temporarily unavailable.",
            ) from error
        return await operation(_fallback_store)


async def enforce_rate_limit(
    *,
    bucket: str,
    identity: str,
    limit: int,
    window_seconds: int = 60,
) -> None:
    if limit <= 0:
        return
    retry_after = await _execute(
        lambda store: store.consume(
            bucket=bucket,
            identity=identity,
            limit=limit,
            window_seconds=window_seconds,
        )
    )
    if retry_after:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Rate limit exceeded. Try again shortly.",
            headers={"Retry-After": str(max(1, int(retry_after)))},
        )


async def check_login_allowed(identity: str) -> None:
    settings = get_settings()
    failures = await _execute(
        lambda store: store.failure_count(
            identity=identity,
            window_seconds=settings.login_lockout_seconds,
        )
    )
    if failures >= settings.login_max_attempts:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many failed login attempts. Try again later.",
            headers={"Retry-After": str(settings.login_lockout_seconds)},
        )


async def record_login_failure(identity: str) -> None:
    settings = get_settings()
    await _execute(
        lambda store: store.record_failure(
            identity=identity,
            window_seconds=settings.login_lockout_seconds,
        )
    )


async def clear_login_failures(identity: str) -> None:
    await _execute(lambda store: store.clear_failures(identity=identity))


async def get_rate_limit_health() -> dict:
    """Expose backend health without leaking Redis credentials."""
    settings = get_settings()
    store = _get_store()
    backend = (
        "redis"
        if isinstance(store, RedisRateLimitStore)
        else "memory"
    )
    healthy = True
    if isinstance(store, RedisRateLimitStore):
        try:
            healthy = await store.ping()
        except Exception:
            healthy = False
    return {
        "backend": backend,
        "healthy": healthy,
        "failure_mode": settings.rate_limit_redis_failure_mode,
        "fallback": "memory",
    }


async def reset_rate_limiter(store: RateLimitStore | None = None) -> None:
    """Replace limiter state; intended for tests and configuration reloads."""
    global _store, _store_signature
    previous = _store
    _store = store
    _store_signature = None
    if previous is not None and previous is not store:
        try:
            await previous.close()
        except Exception:
            pass
    if store is not None:
        # Keep the explicit test store selected across calls.
        store_settings = get_settings()
        _store_signature = (
            store_settings.rate_limit_backend,
            store_settings.redis_url,
            store_settings.rate_limit_redis_prefix,
        )


async def close_rate_limit_store() -> None:
    global _store, _store_signature
    if _store is not None:
        try:
            await _store.close()
        except Exception:
            pass
    _store = None
    _store_signature = None
    await _fallback_store.close()


class ConcurrencyLimiter:
    def __init__(self, limit: int) -> None:
        self._semaphore = asyncio.Semaphore(max(1, limit))

    async def __aenter__(self):
        await self._semaphore.acquire()
        return self

    async def __aexit__(self, exc_type, exc, tb):
        self._semaphore.release()
        return False


_prediction_limiter = ConcurrencyLimiter(
    get_settings().max_concurrent_predictions
)


def get_prediction_limiter() -> ConcurrencyLimiter:
    return _prediction_limiter
