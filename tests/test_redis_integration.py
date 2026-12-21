"""Live Redis integration for the distributed limiter and login lockout.

Skipped unless REDIS_TEST_URL points at a reachable Redis server. CI provides
one so the Lua scripts and cross-process semantics are exercised there:

    REDIS_TEST_URL=redis://127.0.0.1:6379/0 python -m pytest -q \
        tests/test_redis_integration.py
"""

from __future__ import annotations

import asyncio
import os
from uuid import uuid4

import pytest

from middleware.rate_limit_store import RedisRateLimitStore

REDIS_TEST_URL = os.getenv("REDIS_TEST_URL")

pytestmark = pytest.mark.skipif(
    not REDIS_TEST_URL,
    reason="REDIS_TEST_URL is not configured",
)


def test_two_store_instances_share_one_sliding_window():
    prefix = f"chemstudio:test:{uuid4().hex}"
    identity = f"client-{uuid4().hex}"

    async def exercise():
        first = RedisRateLimitStore(REDIS_TEST_URL, prefix=prefix)
        second = RedisRateLimitStore(REDIS_TEST_URL, prefix=prefix)
        try:
            assert await first.ping() is True
            assert await first.consume(
                bucket="upload", identity=identity, limit=2, window_seconds=60
            ) == 0
            assert await second.consume(
                bucket="upload", identity=identity, limit=2, window_seconds=60
            ) == 0
            retry_after = await first.consume(
                bucket="upload", identity=identity, limit=2, window_seconds=60
            )
            assert retry_after >= 1
        finally:
            await first.close()
            await second.close()

    asyncio.run(exercise())


def test_two_store_instances_share_login_lockout_state():
    prefix = f"chemstudio:test:{uuid4().hex}"
    identity = f"login-{uuid4().hex}"

    async def exercise():
        first = RedisRateLimitStore(REDIS_TEST_URL, prefix=prefix)
        second = RedisRateLimitStore(REDIS_TEST_URL, prefix=prefix)
        try:
            assert await first.record_failure(
                identity=identity, window_seconds=60
            ) == 1
            assert await second.record_failure(
                identity=identity, window_seconds=60
            ) == 2
            assert await first.failure_count(
                identity=identity, window_seconds=60
            ) == 2
            await second.clear_failures(identity=identity)
            assert await first.failure_count(
                identity=identity, window_seconds=60
            ) == 0
        finally:
            await first.close()
            await second.close()

    asyncio.run(exercise())
