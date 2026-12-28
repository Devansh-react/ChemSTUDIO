"""Request timeout and prediction concurrency protection tests."""

from __future__ import annotations

import asyncio
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient

from middleware.rate_limit import ConcurrencyLimiter
from middleware.timeout import RequestTimeoutMiddleware


def test_request_timeout_returns_504_without_a_partial_response():
    app = FastAPI()
    app.add_middleware(RequestTimeoutMiddleware, timeout_seconds=0.05)

    @app.get("/slow")
    async def slow():
        await asyncio.sleep(0.5)
        return {"never": "returned"}

    with TestClient(app) as client:
        response = client.get("/slow")

    assert response.status_code == 504
    body = response.json()
    assert body["error"]["code"] == "request_timeout"
    assert body["error"]["message"] == "Request timed out."


def test_prediction_concurrency_limiter_bounds_active_work():
    limiter = ConcurrencyLimiter(2)
    active = 0
    peak = 0

    async def work():
        nonlocal active, peak
        async with limiter:
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.01)
            active -= 1

    async def exercise():
        started = time.perf_counter()
        await asyncio.gather(*(work() for _ in range(8)))
        return time.perf_counter() - started

    elapsed = asyncio.run(exercise())
    assert peak == 2
    assert active == 0
    # Eight 10 ms tasks through two slots must take at least four rounds.
    assert elapsed >= 0.035
