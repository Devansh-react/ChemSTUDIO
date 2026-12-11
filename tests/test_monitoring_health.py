"""Additive operational health and request-correlation tests."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import middleware.rate_limit as rate_limit


def test_database_health_verifies_pgvector_hnsw_and_tables(api_client):
    response = api_client.get("/health/db")
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["available"] is True
    assert payload["pgvector_version"]
    assert payload["embedding_column"] == "vector(384)"
    assert payload["expected_embedding_column"] == "vector(384)"
    assert any(
        index["name"] == "ix_document_embeddings_vector_hnsw"
        and index["valid"] is True
        for index in payload["hnsw_indexes"]
    )
    assert payload["missing_tables"] == []


def test_request_id_is_echoed_and_generated_when_invalid(api_client):
    supplied = api_client.get(
        "/", headers={"X-Request-ID": "client-request-123"}
    )
    assert supplied.status_code == 200
    assert supplied.headers["x-request-id"] == "client-request-123"

    generated = api_client.get("/", headers={"X-Request-ID": "bad id!"})
    assert generated.status_code == 200
    value = generated.headers["x-request-id"]
    assert len(value) == 32
    assert value != "bad id!"


def test_additive_health_endpoints(api_client):
    worker = api_client.get("/health/worker")
    assert worker.status_code == 200, worker.text
    assert worker.json()["status"] == "disabled"
    assert worker.json()["healthy"] is True

    embedding = api_client.get("/health/embedding")
    assert embedding.status_code == 200, embedding.text
    assert embedding.json()["available"] is True
    assert embedding.json()["provider"] == "deterministic"

    upload_dir = Path(os.environ["CHEMSTUDIO_UPLOAD_DIRECTORY"])
    upload_dir.mkdir(parents=True, exist_ok=True)
    storage = api_client.get("/health/storage")
    assert storage.status_code == 200, storage.text
    assert storage.json()["available"] is True


def test_rate_limit_and_metrics_health(api_client):
    asyncio.run(rate_limit.close_rate_limit_store())
    backend = api_client.get("/health/rate-limit")
    assert backend.status_code == 200, backend.text
    assert backend.json()["backend"] == "memory"

    api_client.get("/")
    metrics = api_client.get("/health/metrics")
    assert metrics.status_code == 200
    payload = metrics.json()
    assert "counters" in payload
    assert "observations" in payload
    assert any(
        key.startswith("api.requests") for key in payload["counters"]
    )
    assert any(
        key.startswith("api.request_latency_seconds")
        for key in payload["observations"]
    )
