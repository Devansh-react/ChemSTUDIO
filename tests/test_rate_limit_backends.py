"""Rate-limit backends, shared-state semantics, and Redis failure policy."""

from __future__ import annotations

import asyncio
from uuid import uuid4

import pytest
from fastapi import HTTPException

import middleware.rate_limit as rate_limit
from middleware.rate_limit_store import (
    MemoryRateLimitStore,
    RedisError,
    RedisRateLimitStore,
)


class FailingRedisStore(RedisRateLimitStore):
    """Redis-shaped store whose operations fail without a network connection."""

    def __init__(self) -> None:
        self.prefix = "chemstudio:ratelimit"

    async def consume(self, **kwargs):
        raise RedisError("simulated redis outage")

    async def failure_count(self, **kwargs):
        raise RedisError("simulated redis outage")

    async def record_failure(self, **kwargs):
        raise RedisError("simulated redis outage")

    async def clear_failures(self, **kwargs):
        raise RedisError("simulated redis outage")

    async def close(self) -> None:
        return None


def test_memory_store_enforces_one_sliding_window():
    store = MemoryRateLimitStore()

    async def exercise():
        identity = f"ip-{uuid4().hex}"
        assert await store.consume(
            bucket="upload", identity=identity, limit=2, window_seconds=60
        ) == 0
        assert await store.consume(
            bucket="upload", identity=identity, limit=2, window_seconds=60
        ) == 0
        retry_after = await store.consume(
            bucket="upload", identity=identity, limit=2, window_seconds=60
        )
        assert retry_after >= 1

        # Different buckets and identities do not share capacity.
        assert await store.consume(
            bucket="predict", identity=identity, limit=2, window_seconds=60
        ) == 0
        assert await store.consume(
            bucket="upload", identity="other", limit=2, window_seconds=60
        ) == 0

    asyncio.run(exercise())


def test_memory_store_login_lockout_counter_is_shared_and_clearable():
    store = MemoryRateLimitStore()

    async def exercise():
        identity = f"user-{uuid4().hex}"
        assert await store.failure_count(
            identity=identity, window_seconds=60
        ) == 0
        assert await store.record_failure(
            identity=identity, window_seconds=60
        ) == 1
        assert await store.record_failure(
            identity=identity, window_seconds=60
        ) == 2
        assert await store.failure_count(
            identity=identity, window_seconds=60
        ) == 2
        await store.clear_failures(identity=identity)
        assert await store.failure_count(
            identity=identity, window_seconds=60
        ) == 0

    asyncio.run(exercise())


def test_redis_failure_falls_back_to_local_enforcement(monkeypatch):
    from Config.settings import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "rate_limit_redis_failure_mode", "fallback")
    monkeypatch.setattr(settings, "rate_limit_backend", "auto")
    monkeypatch.setattr(settings, "redis_url", None)
    fake = FailingRedisStore()
    identity = f"fallback-{uuid4().hex}"
    bucket = f"bucket-{uuid4().hex}"

    async def exercise():
        await rate_limit.reset_rate_limiter(fake)
        try:
            await rate_limit.enforce_rate_limit(
                bucket=bucket, identity=identity, limit=1
            )
            with pytest.raises(HTTPException) as raised:
                await rate_limit.enforce_rate_limit(
                    bucket=bucket, identity=identity, limit=1
                )
            assert raised.value.status_code == 429
            assert raised.value.headers["Retry-After"] == "60"
        finally:
            await rate_limit.close_rate_limit_store()

    asyncio.run(exercise())


def test_redis_failure_in_closed_mode_rejects_protected_requests(monkeypatch):
    from Config.settings import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "rate_limit_redis_failure_mode", "closed")
    monkeypatch.setattr(settings, "rate_limit_backend", "auto")
    monkeypatch.setattr(settings, "redis_url", None)
    fake = FailingRedisStore()

    async def exercise():
        await rate_limit.reset_rate_limiter(fake)
        try:
            with pytest.raises(HTTPException) as raised:
                await rate_limit.enforce_rate_limit(
                    bucket="upload",
                    identity=f"closed-{uuid4().hex}",
                    limit=1,
                )
            assert raised.value.status_code == 503
            assert "unavailable" in raised.value.detail.lower()
        finally:
            await rate_limit.close_rate_limit_store()

    asyncio.run(exercise())


def test_login_lockout_policy_uses_the_selected_store(monkeypatch):
    from Config.settings import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "login_max_attempts", 2)
    monkeypatch.setattr(settings, "login_lockout_seconds", 30)
    identity = f"login-{uuid4().hex}"

    async def exercise():
        store = MemoryRateLimitStore()
        await rate_limit.reset_rate_limiter(store)
        try:
            await rate_limit.check_login_allowed(identity)
            await rate_limit.record_login_failure(identity)
            await rate_limit.check_login_allowed(identity)
            await rate_limit.record_login_failure(identity)
            with pytest.raises(HTTPException) as raised:
                await rate_limit.check_login_allowed(identity)
            assert raised.value.status_code == 429
            assert raised.value.headers["Retry-After"] == "30"

            await rate_limit.clear_login_failures(identity)
            await rate_limit.check_login_allowed(identity)
        finally:
            await rate_limit.close_rate_limit_store()

    asyncio.run(exercise())
