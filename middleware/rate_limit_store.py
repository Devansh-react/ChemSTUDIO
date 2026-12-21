"""Rate-limit storage backends.

The in-process store preserves the original single-worker behavior. The Redis
store uses sorted sets and server-side Lua scripts so several API workers share
one sliding window and one login lockout state.
"""

from __future__ import annotations

import hashlib
import time
from collections import defaultdict, deque
from typing import Deque, Protocol
from uuid import uuid4

try:  # redis is a production dependency but keep imports test-friendly.
    from redis.asyncio import Redis
    from redis.exceptions import RedisError
except Exception:  # pragma: no cover - exercised only in minimal installs
    Redis = None  # type: ignore[assignment]

    class RedisError(Exception):  # type: ignore[no-redef]
        pass


class RateLimitStore(Protocol):
    async def consume(
        self, *, bucket: str, identity: str, limit: int, window_seconds: int
    ) -> int:
        """Return 0 when allowed, otherwise retry-after seconds."""

    async def failure_count(self, *, identity: str, window_seconds: int) -> int:
        ...

    async def record_failure(self, *, identity: str, window_seconds: int) -> int:
        ...

    async def clear_failures(self, *, identity: str) -> None:
        ...

    async def close(self) -> None:
        ...


class MemoryRateLimitStore:
    """Sliding-window limiter scoped to one process."""

    def __init__(self) -> None:
        self._buckets: dict[tuple[str, str], Deque[float]] = defaultdict(deque)
        self._login_failures: dict[str, Deque[float]] = defaultdict(deque)

    async def consume(
        self, *, bucket: str, identity: str, limit: int, window_seconds: int
    ) -> int:
        if limit <= 0:
            return 0
        # Every operation below is synchronous, so no await can interleave a
        # second request between the capacity check and the append. Avoiding an
        # asyncio.Lock also keeps this store usable from different event loops
        # (tests and embedded workers), which is not true for a loop-bound lock.
        now = time.monotonic()
        key = (bucket, identity)
        values = self._buckets[key]
        cutoff = now - window_seconds
        while values and values[0] < cutoff:
            values.popleft()
        if len(values) >= limit:
            oldest = values[0] if values else now
            return max(1, int(round(oldest + window_seconds - now)))
        values.append(now)
        return 0

    async def failure_count(self, *, identity: str, window_seconds: int) -> int:
        now = time.monotonic()
        values = self._login_failures[identity]
        cutoff = now - window_seconds
        while values and values[0] < cutoff:
            values.popleft()
        return len(values)

    async def record_failure(self, *, identity: str, window_seconds: int) -> int:
        now = time.monotonic()
        values = self._login_failures[identity]
        cutoff = now - window_seconds
        while values and values[0] < cutoff:
            values.popleft()
        values.append(now)
        return len(values)

    async def clear_failures(self, *, identity: str) -> None:
        self._login_failures.pop(identity, None)

    async def close(self) -> None:
        self._buckets.clear()
        self._login_failures.clear()


_CONSUME_SCRIPT = """
local key = KEYS[1]
local limit = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local member = ARGV[3]
local clock = redis.call('TIME')
local now = tonumber(clock[1]) + tonumber(clock[2]) / 1000000
redis.call('ZREMRANGEBYSCORE', key, '-inf', now - window)
local count = redis.call('ZCARD', key)
if count >= limit then
  local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
  local retry = window
  if oldest[2] then
    retry = math.ceil(tonumber(oldest[2]) + window - now)
  end
  if retry < 1 then retry = 1 end
  return retry
end
redis.call('ZADD', key, now, member)
redis.call('PEXPIRE', key, math.ceil(window * 1000))
return 0
"""

_FAILURE_COUNT_SCRIPT = """
local key = KEYS[1]
local window = tonumber(ARGV[1])
local clock = redis.call('TIME')
local now = tonumber(clock[1]) + tonumber(clock[2]) / 1000000
redis.call('ZREMRANGEBYSCORE', key, '-inf', now - window)
return redis.call('ZCARD', key)
"""

_RECORD_FAILURE_SCRIPT = """
local key = KEYS[1]
local window = tonumber(ARGV[1])
local member = ARGV[2]
local clock = redis.call('TIME')
local now = tonumber(clock[1]) + tonumber(clock[2]) / 1000000
redis.call('ZREMRANGEBYSCORE', key, '-inf', now - window)
redis.call('ZADD', key, now, member)
redis.call('PEXPIRE', key, math.ceil(window * 1000))
return redis.call('ZCARD', key)
"""


def _identity_digest(identity: str) -> str:
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:40]


class RedisRateLimitStore:
    """Shared sliding-window limiter backed by Redis."""

    def __init__(
        self,
        url: str,
        *,
        prefix: str = "chemstudio:ratelimit",
        socket_timeout: float = 2.0,
    ) -> None:
        if Redis is None:
            raise RuntimeError("redis package is not installed")
        self.url = url
        self.prefix = prefix.rstrip(":")
        self._client = Redis.from_url(
            url,
            decode_responses=True,
            socket_connect_timeout=socket_timeout,
            socket_timeout=socket_timeout,
        )

    def _key(self, namespace: str, identity: str) -> str:
        return f"{self.prefix}:{namespace}:{_identity_digest(identity)}"

    async def consume(
        self, *, bucket: str, identity: str, limit: int, window_seconds: int
    ) -> int:
        if limit <= 0:
            return 0
        result = await self._client.eval(
            _CONSUME_SCRIPT,
            1,
            self._key(bucket, identity),
            int(limit),
            int(window_seconds),
            uuid4().hex,
        )
        return int(result or 0)

    async def failure_count(self, *, identity: str, window_seconds: int) -> int:
        result = await self._client.eval(
            _FAILURE_COUNT_SCRIPT,
            1,
            self._key("login", identity),
            int(window_seconds),
        )
        return int(result or 0)

    async def record_failure(self, *, identity: str, window_seconds: int) -> int:
        result = await self._client.eval(
            _RECORD_FAILURE_SCRIPT,
            1,
            self._key("login", identity),
            int(window_seconds),
            uuid4().hex,
        )
        return int(result or 0)

    async def clear_failures(self, *, identity: str) -> None:
        await self._client.delete(self._key("login", identity))

    async def ping(self) -> bool:
        return bool(await self._client.ping())

    async def close(self) -> None:
        await self._client.aclose()
