"""Integration tests for the FastAPI application.

External services (reaction model, LLMs, PDF ingestion, retrieval indexes) are
replaced with deterministic fakes. PostgreSQL, authentication, the supervisor
workflow, and API response contracts are exercised for real.
"""

from __future__ import annotations

from types import SimpleNamespace
from uuid import UUID

import pytest
from sqlalchemy import text

import api.routes as routes
from database.database import Database


class _StubLLMResponse:
    content = "0.9"


class _FakePredictor:
    def __init__(self, request):
        self.request = request

    def predict(self):
        reactants = (
            self.request.get("original_smiles")
            or self.request.get("canonical_smiles")
            or ""
        )
        # Return a chemically plausible product for the SN2 fixture so the
        # stricter reaction validator is exercised with valid chemistry.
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


def test_health_endpoint(api_client):
    response = api_client.get("/")

    assert response.status_code == 200
    assert response.json()["message"] == "Chem Process Studio API Running"


def test_auth_lifecycle(api_client, registered_user):
    login = api_client.post(
        "/auth/login",
        json={
            "email": registered_user["email"],
            "password": registered_user["password"],
        },
    )
    assert login.status_code == 200, login.text
    session_key = login.json()["api_key"]["api_key"]
    headers = {"X-API-Key": session_key}

    me = api_client.get("/auth/me", headers=headers)
    assert me.status_code == 200
    assert me.json()["email"] == registered_user["email"]

    created = api_client.post(
        "/auth/api-keys",
        headers=headers,
        json={"name": "Integration key", "scopes": ["predict", "validate"]},
    )
    assert created.status_code == 200, created.text
    created_key = created.json()
    assert created_key["scopes"] == ["predict", "validate"]

    listed = api_client.get("/auth/api-keys", headers=headers)
    assert listed.status_code == 200
    assert any(
        key["key_prefix"] == created_key["key_prefix"]
        for key in listed.json()
    )

    revoked = api_client.delete(
        f"/auth/api-keys/{created_key['key_prefix']}", headers=headers
    )
    assert revoked.status_code == 200

    revoked_again = api_client.delete(
        f"/auth/api-keys/{created_key['key_prefix']}", headers=headers
    )
    assert revoked_again.status_code == 404


def test_duplicate_registration_is_rejected(api_client, registered_user):
    response = api_client.post(
        "/auth/register",
        json={
            "email": registered_user["email"],
            "password": registered_user["password"],
        },
    )

    assert response.status_code == 409


def test_login_with_wrong_password_is_rejected(api_client, registered_user):
    response = api_client.post(
        "/auth/login",
        json={"email": registered_user["email"], "password": "wrong-password"},
    )

    assert response.status_code == 401


def test_predict_requires_api_key(api_client):
    response = api_client.post(
        "/predict",
        json={"reactants": "CCO", "mechanism": "Oxidation"},
    )

    assert response.status_code == 401


def test_predict_requires_predict_scope(api_client, registered_user):
    created = api_client.post(
        "/auth/api-keys",
        headers=registered_user["headers"],
        json={"name": "validate-only", "scopes": ["validate"]},
    )
    validate_only_key = created.json()["api_key"]

    response = api_client.post(
        "/predict",
        headers={"X-API-Key": validate_only_key},
        json={"reactants": "CCO", "mechanism": "Oxidation"},
    )

    assert response.status_code == 403


def test_predict_invalid_smiles_fails_gracefully(
    api_client, registered_user, fake_externals
):
    response = api_client.post(
        "/predict",
        headers=registered_user["headers"],
        json={"reactants": "not a smiles", "mechanism": "SN2"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["success"] is False
    assert body["prediction"] is None
    assert any("Invalid SMILES" in warning for warning in body["warnings"])


def test_predict_end_to_end_with_persistence(
    api_client, registered_user, fake_externals, test_engine
):
    response = api_client.post(
        "/predict",
        headers=registered_user["headers"],
        json={
            "reactants": "CCO",
            "mechanism": "Oxidation",
            "conditions": {"temperature": "25 C"},
        },
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is True, body["warnings"]
    assert body["prediction"] == "CC=O"
    assert body["mechanism"] == "Oxidation"
    assert body["explanation"] == "Mock explanation report."
    assert body["verification"]["results"]["product_validation"] is True
    assert body["verification"]["scores"]["mechanism_score"] == pytest.approx(0.9)

    user_id = UUID(registered_user["user_id"])
    with test_engine.connect() as conn:
        run = conn.execute(
            text(
                "SELECT id, status FROM workflow_runs "
                "WHERE user_id = :user_id AND smiles = 'CCO' "
                "ORDER BY created_at DESC LIMIT 1"
            ),
            {"user_id": user_id},
        ).one()
        assert run.status == "completed"

        step_count = conn.execute(
            text("SELECT count(*) FROM workflow_steps WHERE workflow_run_id = :run_id"),
            {"run_id": run.id},
        ).scalar_one()
        assert step_count > 0

        prediction = conn.execute(
            text(
                "SELECT prediction, confidence FROM predictions "
                "WHERE workflow_run_id = :run_id "
                "ORDER BY attempt_no DESC LIMIT 1"
            ),
            {"run_id": run.id},
        ).one()
        assert prediction.prediction == "CC=O"
        assert float(prediction.confidence) == pytest.approx(0.92)


class _WrongProductPredictor(_FakePredictor):
    def predict(self):
        result = super().predict()
        result["prediction"] = "COc1ccc(O)cc1"
        return result


def test_rejected_product_is_not_reported_as_success(
    api_client, registered_user, fake_externals, monkeypatch
):
    monkeypatch.setattr(
        "agents.predictor.ReactionPredictor", _WrongProductPredictor
    )

    response = api_client.post(
        "/predict",
        headers=registered_user["headers"],
        json={"reactants": "CCO", "mechanism": "Oxidation"},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is False
    assert body["prediction"] == "COc1ccc(O)cc1"
    assert body["verification"]["results"]["product_validation"] is False
    assert any(
        "carbon_count_exceeded" in warning for warning in body["warnings"]
    )
    assert any(
        "Human review recommended: product_validation_failed" in warning
        for warning in body["warnings"]
    )


def test_llm_fallback_replaces_rejected_remote_prediction(
    api_client, registered_user, fake_externals, monkeypatch
):
    monkeypatch.setenv("ENABLE_LLM_PREDICTION_FALLBACK", "1")
    monkeypatch.setattr(
        "agents.predictor.ReactionPredictor", _WrongProductPredictor
    )
    monkeypatch.setattr(
        "agents.predictor.call_llm",
        lambda prompt: SimpleNamespace(content="CC=O"),
    )

    response = api_client.post(
        "/predict",
        headers=registered_user["headers"],
        json={"reactants": "CCO", "mechanism": "Oxidation"},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is True
    assert body["prediction"] == "CC=O"
    assert body["verification"]["results"]["product_validation"] is True
    assert any(
        "used LLM fallback prediction" in warning
        for warning in body["warnings"]
    )


def test_predict_with_retrieved_literature_context(
    api_client, registered_user, fake_externals, monkeypatch
):
    def fake_pdf_upload(state, user_id=None):
        return {
            "pdf_ingested": True,
            "external_doc_available": True,
            "document_ids": ["doc-checksum-1"],
            "ingestion_results": [
                {
                    "path": "fake.pdf",
                    "success": True,
                    "document_id": "doc-checksum-1",
                    "db_document_id": None,
                    "chunks_created": 1,
                }
            ],
            "warnings": [],
        }

    def fake_retrieve(query, k=30, metadata_filter=None):
        return [
            {
                "chunk_id": "chunk-1",
                "content": "Polar aprotic solvents like DMF favor SN2 reactions.",
                "metadata": {
                    "pdf_name": "test_literature.pdf",
                    "page": 0,
                    "document_id": "doc-checksum-1",
                },
                "rrf_score": 0.03,
                "rank": 1,
                "dense_rank": 1,
                "bm25_rank": 1,
            }
        ]

    def fake_rerank(query, candidates, top_k=8):
        return candidates[:top_k]

    monkeypatch.setattr(routes, "pdf_upload", fake_pdf_upload)
    monkeypatch.setattr("agents.retriever.hybrid_retrieve_context", fake_retrieve)
    monkeypatch.setattr("agents.retriever.rerank_candidates", fake_rerank)

    response = api_client.post(
        "/predict",
        headers=registered_user["headers"],
        json={
            "reactants": "CCBr.[Na+].[C-]#N",
            "mechanism": "SN2",
            "conditions": {"solvent": "DMF"},
            "pdf_context": ["fake.pdf"],
        },
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is True
    assert body["metadata"]["document_ids"] == ["doc-checksum-1"]
    assert body["metadata"]["ingestion_results"][0]["success"] is True

    retrieved = body["metadata"]["retrieved_context"]
    assert len(retrieved) == 1
    assert retrieved[0]["source"] == "test_literature.pdf"
    assert "SN2" in retrieved[0]["content"]
    assert body["verification"]["results"]["retrieved_context_validation"] is True
