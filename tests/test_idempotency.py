"""End-to-end and service-level verification of /predict idempotency.

Covers the full 24-hour Idempotency-Key contract:
- first request executes and is stored;
- identical repeat replays the stored response without re-running the workflow;
- a different payload with the same key is rejected with 409;
- concurrent duplicates execute exactly once across API requests and across
  separate Database/DatabaseService instances (simulated workers);
- model timeout failures release the key so retries can execute;
- workflow exceptions return the standard error envelope and release the key;
- expired records (older than 24 hours) are reclaimed and reprocessed;
- expired rows can be purged.
"""

from __future__ import annotations

import asyncio
import json
import threading
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import text

import api.routes as routes
from agents.supervisor import SupervisorAgent as RealSupervisor
from database.database import Database
from database.service import DatabaseService
from services.cleanup_worker import CleanupWorker
from tools.prediction.Rxn_predict_tool import PredictionAPIError


class _StubLLMResponse:
    content = "0.9"


class _FakePredictor:
    mode = "ok"
    calls: list[dict] = []

    def __init__(self, request):
        self.request = request

    def predict(self):
        type(self).calls.append(self.request)
        if type(self).mode == "timeout":
            raise PredictionAPIError("Prediction request timed out.")
        reactants = (
            self.request.get("original_smiles")
            or self.request.get("canonical_smiles")
            or ""
        )
        prediction = "CCC#N" if "Br" in reactants else "CC=O"
        return {
            "success": True,
            "prediction": prediction,
            "confidence": 0.92,
            "mechanism": self.request.get("mechanism"),
            "prediction_metadata": {
                "model": "fake-predictor",
                "version": "test",
                "timestamp": "2026-01-01T00:00:00",
                "used_external_context": bool(
                    self.request.get("retrieved_context")
                ),
                "conditions_provided": bool(self.request.get("conditions")),
            },
        }

    def close(self):
        pass


@pytest.fixture
def fake_externals(monkeypatch: pytest.MonkeyPatch, test_database_url: str):
    _FakePredictor.mode = "ok"
    _FakePredictor.calls = []
    monkeypatch.setattr(routes, "Database", lambda: Database(test_database_url))
    monkeypatch.setattr("agents.predictor.ReactionPredictor", _FakePredictor)
    monkeypatch.setenv("ENABLE_LLM_PREDICTION_FALLBACK", "0")
    monkeypatch.setattr(
        "tools.verification.Context_verifier.call_llm",
        lambda prompt: _StubLLMResponse(),
    )
    monkeypatch.setattr(
        "tools.verification.mechaism_verifier.call_llm",
        lambda prompt: _StubLLMResponse(),
    )
    monkeypatch.setattr(
        "agents.explainer.call_llm",
        lambda prompt: SimpleNamespace(content="Mock explanation report."),
    )


def _headers(user: dict, *, xff: str | None = None) -> dict:
    headers = dict(user["headers"])
    if xff:
        headers["X-Forwarded-For"] = xff
    return headers


def _payload(reactants: str = "CCO", mechanism: str = "Oxidation", **extra) -> dict:
    return {
        "reactants": reactants,
        "mechanism": mechanism,
        "conditions": {"temperature": "25 C"},
        **extra,
    }


def _idempotency_rows(test_engine, user_id: str, key: str) -> list[dict]:
    with test_engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT status, request_hash, response_status_code, "
                "response_body, expires_at "
                "FROM idempotency_records "
                "WHERE user_id = :user_id AND idempotency_key = :key"
            ),
            {"user_id": UUID(user_id), "key": key},
        ).mappings().all()
    return [dict(row) for row in rows]


def _run_counts(test_engine, user_id: str) -> tuple[int, int]:
    with test_engine.connect() as conn:
        runs = conn.execute(
            text(
                "SELECT count(*) FROM workflow_runs WHERE user_id = :user_id"
            ),
            {"user_id": UUID(user_id)},
        ).scalar_one()
        predictions = conn.execute(
            text(
                "SELECT count(*) FROM predictions p "
                "JOIN workflow_runs r ON r.id = p.workflow_run_id "
                "WHERE r.user_id = :user_id"
            ),
            {"user_id": UUID(user_id)},
        ).scalar_one()
    return int(runs), int(predictions)


def test_first_request_repeat_and_different_payload(
    api_client, registered_user, fake_externals, test_engine
):
    key = f"idem-{uuid4().hex}"
    headers = {
        **_headers(registered_user, xff=f"198.51.100.{uuid4().int % 200 + 1}"),
        "Idempotency-Key": key,
    }
    payload = _payload()

    first = api_client.post("/predict", headers=headers, json=payload)
    assert first.status_code == 200, first.text
    assert "idempotency-replayed" not in first.headers
    first_body = first.json()
    assert first_body["success"] is True
    assert first_body["prediction"] == "CC=O"
    assert first_body["metadata"]["workflow_run_id"]
    predictor_calls_after_first = len(_FakePredictor.calls)
    assert predictor_calls_after_first >= 1
    runs_after_first, preds_after_first = _run_counts(
        test_engine, registered_user["user_id"]
    )
    assert runs_after_first == 1
    assert preds_after_first >= 1

    repeated = api_client.post("/predict", headers=headers, json=payload)
    assert repeated.status_code == 200, repeated.text
    assert repeated.headers["idempotency-replayed"] == "true"
    assert repeated.json() == first_body
    assert _run_counts(test_engine, registered_user["user_id"]) == (
        runs_after_first,
        preds_after_first,
    )
    assert len(_FakePredictor.calls) == predictor_calls_after_first

    rows = _idempotency_rows(test_engine, registered_user["user_id"], key)
    assert len(rows) == 1
    assert rows[0]["status"] == "completed"
    assert rows[0]["response_status_code"] == 200
    stored = rows[0]["response_body"]
    if isinstance(stored, str):
        stored = json.loads(stored)
    assert stored == first_body

    mismatch = api_client.post(
        "/predict",
        headers=headers,
        json=_payload(mechanism="SN2"),
    )
    assert mismatch.status_code == 409
    body = mismatch.json()
    assert body["error"]["code"] == "idempotency_key_conflict"
    assert body["error"]["request_id"] == mismatch.headers["x-request-id"]
    assert _run_counts(test_engine, registered_user["user_id"]) == (
        runs_after_first,
        preds_after_first,
    )

    # Idempotency keys are scoped per user, not globally.
    other = api_client.post(
        "/auth/register",
        json={
            "email": f"idem_other_{uuid4().hex[:12]}@example.com",
            "password": "SecurePass123!",
        },
    )
    assert other.status_code == 201, other.text
    other_user = other.json()
    other_headers = {
        "X-API-Key": other_user["api_key"]["api_key"],
        "X-Forwarded-For": f"198.51.100.{uuid4().int % 200 + 1}",
        "Idempotency-Key": key,
    }
    other_response = api_client.post(
        "/predict", headers=other_headers, json=payload
    )
    assert other_response.status_code == 200, other_response.text
    assert "idempotency-replayed" not in other_response.headers
    assert other_response.json()["success"] is True


def test_invalid_idempotency_key_headers_are_rejected(
    api_client, registered_user, fake_externals
):
    headers = _headers(
        registered_user, xff=f"198.51.100.{uuid4().int % 200 + 1}"
    )
    for invalid in ("   ", "x" * 256):
        response = api_client.post(
            "/predict",
            headers={**headers, "Idempotency-Key": invalid},
            json=_payload(),
        )
        assert response.status_code == 400
        body = response.json()
        assert body["error"]["code"] == "invalid_idempotency_key"
        assert body["error"]["request_id"] == response.headers["x-request-id"]


def test_concurrent_api_duplicates_execute_once(
    api_client, registered_user, fake_externals, test_engine, monkeypatch
):
    entered = threading.Event()
    release = threading.Event()

    class _BlockingSupervisor(RealSupervisor):
        def run(self, state):
            entered.set()
            assert release.wait(timeout=15), "test did not release supervisor"
            return super().run(state)

    monkeypatch.setattr(routes, "SupervisorAgent", _BlockingSupervisor)

    key = f"concurrent-{uuid4().hex}"
    headers = {
        **_headers(registered_user, xff=f"198.51.100.{uuid4().int % 200 + 1}"),
        "Idempotency-Key": key,
    }
    payload = _payload()
    results: dict[str, object] = {}

    def first_request():
        results["first"] = api_client.post(
            "/predict", headers=headers, json=payload
        )

    worker = threading.Thread(target=first_request, daemon=True)
    worker.start()
    assert entered.wait(timeout=15), "first request never entered supervisor"

    duplicate = api_client.post("/predict", headers=headers, json=payload)
    assert duplicate.status_code == 409
    assert (
        duplicate.json()["error"]["code"]
        == "idempotency_request_in_progress"
    )
    # The first request is still blocked before the workflow run is created.
    assert _run_counts(test_engine, registered_user["user_id"]) == (0, 0)

    release.set()
    worker.join(timeout=30)
    assert not worker.is_alive()

    first = results["first"]
    assert first.status_code == 200, first.text
    first_body = first.json()
    assert first_body["success"] is True
    assert "idempotency-replayed" not in first.headers

    rows = _idempotency_rows(test_engine, registered_user["user_id"], key)
    assert len(rows) == 1 and rows[0]["status"] == "completed"

    replay = api_client.post("/predict", headers=headers, json=payload)
    assert replay.status_code == 200
    assert replay.headers["idempotency-replayed"] == "true"
    assert replay.json() == first_body
    # Only the first workflow run was created for this user.
    runs, _ = _run_counts(test_engine, registered_user["user_id"])
    assert runs == 1


def test_model_timeout_failure_releases_key_for_retry(
    api_client, registered_user, fake_externals, test_engine
):
    key = f"timeout-{uuid4().hex}"
    headers = {
        **_headers(registered_user, xff=f"198.51.100.{uuid4().int % 200 + 1}"),
        "Idempotency-Key": key,
    }
    payload = _payload()

    _FakePredictor.mode = "timeout"
    failed = api_client.post("/predict", headers=headers, json=payload)
    assert failed.status_code == 200, failed.text
    failed_body = failed.json()
    assert failed_body["success"] is False
    assert failed_body["prediction"] is None
    assert any(
        "unavailable" in warning.lower()
        for warning in failed_body["warnings"]
    )
    assert _idempotency_rows(test_engine, registered_user["user_id"], key) == []

    _FakePredictor.mode = "ok"
    retried = api_client.post("/predict", headers=headers, json=payload)
    assert retried.status_code == 200, retried.text
    retried_body = retried.json()
    assert retried_body["success"] is True
    assert retried_body["prediction"] == "CC=O"
    assert "idempotency-replayed" not in retried.headers
    rows = _idempotency_rows(test_engine, registered_user["user_id"], key)
    assert len(rows) == 1 and rows[0]["status"] == "completed"


def test_workflow_exception_returns_envelope_and_releases_key(
    api_client, registered_user, fake_externals, test_engine, monkeypatch
):
    class _ExplodingSupervisor(RealSupervisor):
        last_run_id = None

        def run(self, state):
            type(self).last_run_id = uuid4()
            self.workflow_run_id = type(self).last_run_id
            raise RuntimeError("synthetic workflow failure")

    monkeypatch.setattr(routes, "SupervisorAgent", _ExplodingSupervisor)

    key = f"exception-{uuid4().hex}"
    headers = {
        **_headers(registered_user, xff=f"198.51.100.{uuid4().int % 200 + 1}"),
        "Idempotency-Key": key,
    }
    payload = _payload()

    async def invoke():
        transport = httpx.ASGITransport(
            app=api_client.app, raise_app_exceptions=False
        )
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            return await client.post("/predict", headers=headers, json=payload)

    failed = asyncio.run(invoke())
    assert failed.status_code == 500
    body = failed.json()
    assert body["error"]["code"] == "internal_error"
    assert "synthetic workflow failure" not in body["error"]["message"]
    assert body["error"]["request_id"] == failed.headers["x-request-id"]
    assert body["error"]["workflow_run_id"] == str(
        _ExplodingSupervisor.last_run_id
    )
    assert _idempotency_rows(test_engine, registered_user["user_id"], key) == []

    monkeypatch.setattr(routes, "SupervisorAgent", RealSupervisor)
    retried = api_client.post("/predict", headers=headers, json=payload)
    assert retried.status_code == 200, retried.text
    assert retried.json()["success"] is True
    assert "idempotency-replayed" not in retried.headers
    rows = _idempotency_rows(test_engine, registered_user["user_id"], key)
    assert len(rows) == 1 and rows[0]["status"] == "completed"


def test_expired_idempotency_key_is_reprocessed(
    api_client, registered_user, fake_externals, test_engine
):
    key = f"expiry-{uuid4().hex}"
    headers = {
        **_headers(registered_user, xff=f"198.51.100.{uuid4().int % 200 + 1}"),
        "Idempotency-Key": key,
    }
    payload = _payload()

    first = api_client.post("/predict", headers=headers, json=payload)
    assert first.status_code == 200, first.text
    first_body = first.json()
    runs_after_first, _ = _run_counts(test_engine, registered_user["user_id"])

    with test_engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE idempotency_records "
                "SET expires_at = now() - interval '1 hour' "
                "WHERE user_id = :user_id AND idempotency_key = :key"
            ),
            {"user_id": UUID(registered_user["user_id"]), "key": key},
        )

    second = api_client.post("/predict", headers=headers, json=payload)
    assert second.status_code == 200, second.text
    assert "idempotency-replayed" not in second.headers
    second_body = second.json()
    assert second_body["success"] is True
    assert (
        second_body["metadata"]["workflow_run_id"]
        != first_body["metadata"]["workflow_run_id"]
    )
    runs_after_second, _ = _run_counts(
        test_engine, registered_user["user_id"]
    )
    assert runs_after_second == runs_after_first + 1

    replay = api_client.post("/predict", headers=headers, json=payload)
    assert replay.status_code == 200
    assert replay.headers["idempotency-replayed"] == "true"
    assert replay.json() == second_body


def test_idempotency_is_atomic_across_workers_and_sessions(
    registered_user, test_database_url, test_engine
):
    user_id = UUID(registered_user["user_id"])
    key = f"workers-{uuid4().hex}"
    request_hash = "a" * 64

    async def exercise():
        databases = [Database(test_database_url) for _ in range(4)]
        for database in databases:
            database.initialize()
        services = [DatabaseService(database) for database in databases]
        try:
            outcomes = await asyncio.gather(
                *(
                    service.acquire_idempotency_record(
                        user_id=user_id,
                        endpoint=routes.IDEMPOTENCY_ENDPOINT,
                        idempotency_key=key,
                        request_hash=request_hash,
                    )
                    for service in services
                )
            )
            states = [outcome.state for outcome in outcomes]
            assert states.count("acquired") == 1
            assert states.count("in_progress") == 3

            completed = await services[0].complete_idempotency_record(
                user_id=user_id,
                endpoint=routes.IDEMPOTENCY_ENDPOINT,
                idempotency_key=key,
                request_hash=request_hash,
                response_status_code=200,
                response_body={"success": True, "prediction": "CC=O"},
            )
            assert completed is True

            replay = await services[1].acquire_idempotency_record(
                user_id=user_id,
                endpoint=routes.IDEMPOTENCY_ENDPOINT,
                idempotency_key=key,
                request_hash=request_hash,
            )
            assert replay.state == "replay"
            assert replay.record is not None
            assert replay.record.response_body == {
                "success": True,
                "prediction": "CC=O",
            }

            mismatch = await services[2].acquire_idempotency_record(
                user_id=user_id,
                endpoint=routes.IDEMPOTENCY_ENDPOINT,
                idempotency_key=key,
                request_hash="b" * 64,
            )
            assert mismatch.state == "mismatch"

            purged = await services[3].purge_expired_idempotency_records()
            assert purged >= 0
        finally:
            for database in databases:
                await database.close()

    asyncio.run(exercise())

    # The row is visible to a separate synchronous connection as well.
    rows = _idempotency_rows(test_engine, str(user_id), key)
    assert len(rows) == 1


def test_purge_expired_idempotency_records_removes_only_expired_rows(
    registered_user, test_database_url, test_engine
):
    user_id = UUID(registered_user["user_id"])
    expired_key = f"purge-expired-{uuid4().hex}"
    live_key = f"purge-live-{uuid4().hex}"

    async def exercise():
        database = Database(test_database_url)
        database.initialize()
        service = DatabaseService(database)
        try:
            for key in (expired_key, live_key):
                outcome = await service.acquire_idempotency_record(
                    user_id=user_id,
                    endpoint=routes.IDEMPOTENCY_ENDPOINT,
                    idempotency_key=key,
                    request_hash="c" * 64,
                )
                assert outcome.state == "acquired"
            async with database.session() as session:
                await session.execute(
                    text(
                        "UPDATE idempotency_records "
                        "SET expires_at = now() - interval '2 hours' "
                        "WHERE user_id = :user_id AND idempotency_key = :key"
                    ),
                    {"user_id": user_id, "key": expired_key},
                )
            purged = await service.purge_expired_idempotency_records()
            assert purged >= 1
        finally:
            await database.close()

    asyncio.run(exercise())
    assert _idempotency_rows(test_engine, str(user_id), expired_key) == []
    assert len(_idempotency_rows(test_engine, str(user_id), live_key)) == 1


def test_cleanup_worker_purges_expired_idempotency_records(
    registered_user, test_database_url, test_engine
):
    user_id = UUID(registered_user["user_id"])
    expired_key = f"worker-purge-expired-{uuid4().hex}"
    live_key = f"worker-purge-live-{uuid4().hex}"
    later_expired_key = f"worker-purge-later-{uuid4().hex}"

    async def exercise():
        database = Database(test_database_url)
        database.initialize()
        service = DatabaseService(database)
        try:
            for key in (expired_key, live_key, later_expired_key):
                outcome = await service.acquire_idempotency_record(
                    user_id=user_id,
                    endpoint=routes.IDEMPOTENCY_ENDPOINT,
                    idempotency_key=key,
                    request_hash="d" * 64,
                )
                assert outcome.state == "acquired"
            async with database.session() as session:
                await session.execute(
                    text(
                        "UPDATE idempotency_records "
                        "SET expires_at = now() - interval '2 hours' "
                        "WHERE user_id = :user_id AND idempotency_key = :key"
                    ),
                    {"user_id": user_id, "key": expired_key},
                )
            worker = CleanupWorker(
                database,
                poll_seconds=0.1,
                batch_size=20,
                lease_seconds=30,
                idempotency_purge_interval_seconds=3600,
            )
            await worker.run_once()
            assert worker.health(enabled=True)["idempotency_records_purged"] >= 1

            # A second poll inside the interval must not run bulk purge again.
            async with database.session() as session:
                await session.execute(
                    text(
                        "UPDATE idempotency_records "
                        "SET expires_at = now() - interval '2 hours' "
                        "WHERE user_id = :user_id AND idempotency_key = :key"
                    ),
                    {"user_id": user_id, "key": later_expired_key},
                )
            await worker.run_once()
        finally:
            await database.close()

    asyncio.run(exercise())
    assert _idempotency_rows(test_engine, str(user_id), expired_key) == []
    assert len(_idempotency_rows(test_engine, str(user_id), live_key)) == 1
    assert len(_idempotency_rows(test_engine, str(user_id), later_expired_key)) == 1
