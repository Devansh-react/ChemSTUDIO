"""Integration tests for the FastAPI application.

External services (reaction model, LLMs, PDF ingestion, retrieval indexes) are
replaced with deterministic fakes. PostgreSQL, authentication, the supervisor
workflow, and API response contracts are exercised for real.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import insert, text

import api.routes as routes
from api.auth import hash_api_key
from database.database import Database
from database.models import ApiKey, Document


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


def test_health_reports_api_database_and_model_separately(
    api_client, monkeypatch
):
    import api.main as main

    monkeypatch.setattr(
        main,
        "_model_health",
        lambda: {
            "configured": True,
            "available": False,
            "detail": "Prediction model health check failed.",
        },
    )

    response = api_client.get("/health")

    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "degraded"
    assert body["api"] == "available"
    assert body["database"] == "available"
    assert body["model"] == {
        "configured": True,
        "available": False,
        "detail": "Prediction model health check failed.",
    }


def test_health_returns_ok_when_dependencies_are_available(
    api_client, monkeypatch
):
    import api.main as main

    monkeypatch.setattr(
        main,
        "_model_health",
        lambda: {
            "configured": True,
            "available": True,
            "detail": None,
        },
    )

    response = api_client.get("/health")

    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert response.json()["model"]["available"] is True


def test_health_liveness_does_not_check_dependencies(api_client, monkeypatch):
    import api.main as main

    monkeypatch.setattr(
        main,
        "_model_health",
        lambda: (_ for _ in ()).throw(
            AssertionError("liveness must not check the model")
        ),
    )

    response = api_client.get("/health/live")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "api": "available"}


def test_health_check_never_runs_reaction_prediction(api_client, monkeypatch):
    import api.main as main

    class _HealthOnlyPredictor:
        def __init__(self, request):
            self.request = request

        def check_health(self, timeout=2):
            return True

        def predict(self):
            raise AssertionError("health checks must not run prediction")

        def close(self):
            pass

    monkeypatch.setattr(main, "ReactionPredictor", _HealthOnlyPredictor)
    monkeypatch.setenv("REACTION_T5V2_ENDPOINT", "https://model.invalid")

    response = api_client.get("/health")

    assert response.status_code == 200


def test_health_returns_503_when_database_is_unavailable(
    api_client, monkeypatch
):
    import api.main as main
    from api.auth import get_db_service

    class _BrokenDatabase:
        def session(self):
            raise RuntimeError("database offline")

    class _BrokenDatabaseService:
        db = _BrokenDatabase()

    monkeypatch.setattr(
        main,
        "_model_health",
        lambda: {
            "configured": True,
            "available": True,
            "detail": None,
        },
    )

    app = api_client.app
    original_override = app.dependency_overrides.get(get_db_service)
    app.dependency_overrides[get_db_service] = (
        lambda: _BrokenDatabaseService()
    )
    try:
        response = api_client.get("/health")
    finally:
        if original_override is None:
            app.dependency_overrides.pop(get_db_service, None)
        else:
            app.dependency_overrides[get_db_service] = original_override

    assert response.status_code == 503
    assert response.json()["database"] == "unavailable"


def test_cors_preflight_allows_configured_frontend_origin(api_client):
    response = api_client.options(
        "/predict",
        headers={
            "Origin": "http://localhost:8501",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "X-API-Key,Content-Type",
        },
    )

    assert response.status_code == 200
    assert (
        response.headers["access-control-allow-origin"]
        == "http://localhost:8501"
    )
    assert "x-api-key" in response.headers[
        "access-control-allow-headers"
    ].lower()


def test_cors_rejects_unconfigured_origin(api_client):
    response = api_client.options(
        "/predict",
        headers={
            "Origin": "https://evil.example",
            "Access-Control-Request-Method": "POST",
        },
    )

    assert response.status_code == 400
    assert "access-control-allow-origin" not in response.headers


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


def test_default_api_key_scopes_and_scope_validation(api_client):
    email = f"scopes_{uuid4().hex[:12]}@example.com"
    password = "SecurePass123!"
    registered = api_client.post(
        "/auth/register",
        json={"email": email, "password": password},
    )
    assert registered.status_code == 201, registered.text
    assert registered.json()["api_key"]["scopes"] == ["predict"]

    login = api_client.post(
        "/auth/login", json={"email": email, "password": password}
    )
    assert login.status_code == 200, login.text
    assert login.json()["api_key"]["scopes"] == ["predict"]
    headers = {"X-API-Key": registered.json()["api_key"]["api_key"]}

    omitted = api_client.post(
        "/auth/api-keys",
        headers=headers,
        json={"name": "default-scopes"},
    )
    assert omitted.status_code == 200, omitted.text
    assert omitted.json()["scopes"] == ["predict"]

    empty = api_client.post(
        "/auth/api-keys",
        headers=headers,
        json={"name": "no-scopes", "scopes": []},
    )
    assert empty.status_code == 200, empty.text
    assert empty.json()["scopes"] == []
    denied = api_client.post(
        "/predict",
        headers={"X-API-Key": empty.json()["api_key"]},
        json={"reactants": "CCO", "mechanism": "Oxidation"},
    )
    assert denied.status_code == 403
    denied_body = denied.json()
    assert denied_body["error"]["code"] == "forbidden"
    assert "predict" in denied_body["error"]["message"]
    assert denied_body["error"]["request_id"] == denied.headers["x-request-id"]

    unsupported = api_client.post(
        "/auth/api-keys",
        headers=headers,
        json={"name": "bad-scope", "scopes": ["predict", "admin"]},
    )
    assert unsupported.status_code == 422
    unsupported_body = unsupported.json()
    assert unsupported_body["error"]["code"] == "validation_error"
    assert unsupported_body["error"]["details"][0]["field"] == "scopes"
    assert "Unsupported API key scope" in unsupported_body["error"]["details"][0][
        "message"
    ]

    frontend_scopes = [
        "predict",
        "documents:read",
        "documents:write",
        "reviews:read",
        "reviews:write",
    ]
    frontend = api_client.post(
        "/auth/api-keys",
        headers=headers,
        json={"name": "frontend", "scopes": frontend_scopes},
    )
    assert frontend.status_code == 200, frontend.text
    assert frontend.json()["scopes"] == frontend_scopes


def test_registration_stores_argon2_password_hash(
    api_client, registered_user, test_engine
):
    with test_engine.connect() as conn:
        stored_hash = conn.execute(
            text("SELECT hashed_password FROM users WHERE id = :user_id"),
            {"user_id": UUID(registered_user["user_id"])},
        ).scalar_one()

    assert stored_hash.startswith("$argon2id$")
    assert registered_user["password"] not in stored_hash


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


def test_legacy_password_hash_is_upgraded_on_login(
    api_client, registered_user, test_engine
):
    salt = "legacy-salt"
    legacy_hash = hashlib.sha256(
        (registered_user["password"] + salt).encode()
    ).hexdigest()

    with test_engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE users SET hashed_password = :hashed_password "
                "WHERE id = :user_id"
            ),
            {
                "hashed_password": f"{salt}:{legacy_hash}",
                "user_id": UUID(registered_user["user_id"]),
            },
        )

    login = api_client.post(
        "/auth/login",
        json={
            "email": registered_user["email"],
            "password": registered_user["password"],
        },
    )

    assert login.status_code == 200, login.text
    with test_engine.connect() as conn:
        upgraded = conn.execute(
            text("SELECT hashed_password FROM users WHERE id = :user_id"),
            {"user_id": UUID(registered_user["user_id"])},
        ).scalar_one()
    assert upgraded.startswith("$argon2id$")
    assert upgraded != f"{salt}:{legacy_hash}"


def test_expired_api_key_returns_403_not_500(
    api_client, registered_user, test_engine
):
    raw_key = f"cs_expired_{uuid4().hex[:24]}"
    with test_engine.begin() as conn:
        conn.execute(
            insert(ApiKey).values(
                user_id=UUID(registered_user["user_id"]),
                key_prefix="cs_expired",
                key_hash=hash_api_key(raw_key),
                name="Expired key",
                scopes=["predict"],
                expires_at=datetime.now(timezone.utc) - timedelta(hours=1),
            )
        )

    response = api_client.get(
        "/auth/me", headers={"X-API-Key": raw_key}
    )

    assert response.status_code == 403
    body = response.json()
    assert body["error"]["code"] == "forbidden"
    assert body["error"]["message"] == "API key expired"


def test_deactivated_user_key_is_rejected(
    api_client, registered_user, test_engine
):
    with test_engine.begin() as conn:
        conn.execute(
            text("UPDATE users SET is_active = false WHERE id = :user_id"),
            {"user_id": UUID(registered_user["user_id"])},
        )

    response = api_client.get(
        "/auth/me", headers=registered_user["headers"]
    )

    assert response.status_code == 403
    body = response.json()
    assert body["error"]["code"] == "forbidden"
    assert body["error"]["message"] == "Account is deactivated"


def test_predict_requires_api_key(api_client):
    response = api_client.post(
        "/predict",
        json={"reactants": "CCO", "mechanism": "Oxidation"},
    )

    assert response.status_code == 401
    body = response.json()
    assert body["error"]["code"] == "unauthorized"
    assert body["error"]["request_id"] == response.headers["x-request-id"]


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
    assert body["confidence"] == pytest.approx(0.92)
    assert body["mechanism"] == "Oxidation"
    assert body["explanation"] == "Mock explanation report."
    assert body["verification"]["results"]["product_validation"] is True
    assert body["verification"]["scores"]["mechanism_score"] == pytest.approx(0.9)
    # Legacy fake-predictor metadata has no candidate list: ProductRanker
    # emits an empty ranking and the verifier keeps the legacy verified path.
    assert body["verification"]["status"] == "verified"
    assert body["metadata"]["verification_status"] == "verified"
    assert body["metadata"]["selection_metadata"]["selection_mode"] == (
        "legacy_verification"
    )
    assert body["metadata"]["product_ranking"]["candidates"] == []
    assert body["metadata"]["original_prediction"] == "CC=O"
    assert body["metadata"]["selected_candidate"]["smiles"] == "CC=O"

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

        rows = conn.execute(
            text(
                "SELECT attempt_no, prediction, confidence, prediction_metadata "
                "FROM predictions "
                "WHERE workflow_run_id = :run_id "
                "ORDER BY attempt_no ASC"
            ),
            {"run_id": run.id},
        ).all()
        # Attempt 1 preserves the historical predictor row and its numeric
        # model score; the final row is the post-verifier outcome.
        assert rows[0].attempt_no == 1
        assert all(
            row.attempt_no == index + 1 for index, row in enumerate(rows)
        )
        assert len(rows) >= 2
        assert rows[0].prediction == "CC=O"
        assert float(rows[0].confidence) == pytest.approx(0.92)
        final_row = rows[-1]
        assert final_row.prediction == "CC=O"
        assert final_row.confidence is None
        assert final_row.prediction_metadata["finalized"] is True
        assert final_row.prediction_metadata["confidence_assessment"][
            "confidence_level"
        ] in {"high", "medium", "low", "uncertain"}
        assert final_row.prediction_metadata["mechanism_inference"][
            "mechanism"
        ] in {"SN1", "SN2", "Oxidation", "unknown", "uncertain"}
        assert final_row.prediction_metadata["verification_metadata"][
            "status"
        ] == "verified"


class _WrongProductPredictor(_FakePredictor):
    def predict(self):
        from tools.prediction.Rxn_predict_tool import PredictionAPIError

        raise PredictionAPIError(
            "No chemically valid candidate was returned by the model."
        )


class _NoConfidencePredictor(_FakePredictor):
    def predict(self):
        result = super().predict()
        result.pop("confidence", None)
        return result


def test_missing_model_confidence_is_returned_as_null(
    api_client, registered_user, fake_externals, test_engine, monkeypatch
):
    monkeypatch.setattr(
        "agents.predictor.ReactionPredictor", _NoConfidencePredictor
    )

    response = api_client.post(
        "/predict",
        headers=registered_user["headers"],
        json={"reactants": "CCO", "mechanism": "Oxidation"},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is True
    assert body["confidence"] is None

    with test_engine.connect() as conn:
        confidence = conn.execute(
            text(
                "SELECT p.confidence FROM predictions p "
                "JOIN workflow_runs r ON r.id = p.workflow_run_id "
                "WHERE r.user_id = :user_id "
                "ORDER BY p.created_at DESC LIMIT 1"
            ),
            {"user_id": UUID(registered_user["user_id"])},
        ).scalar_one()
    assert confidence is None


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
    assert body["prediction"] is None
    assert any(
        "Prediction service unavailable" in warning
        for warning in body["warnings"]
    )


def test_llm_fallback_no_longer_triggered_by_candidate_validation(
    api_client, registered_user, fake_externals, monkeypatch
):
    monkeypatch.setattr(
        "agents.predictor.ReactionPredictor", _WrongProductPredictor
    )
    monkeypatch.setenv("ENABLE_LLM_PREDICTION_FALLBACK", "1")
    llm_called = []

    def tracking_llm(prompt):
        llm_called.append(prompt)
        return SimpleNamespace(content="CC=O")

    monkeypatch.setattr("agents.predictor.call_llm", tracking_llm)

    response = api_client.post(
        "/predict",
        headers=registered_user["headers"],
        json={"reactants": "CCO", "mechanism": "Oxidation"},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is False
    assert body["prediction"] is None
    # LLM fallback must not be triggered by candidate validation failure
    assert llm_called == []
    assert not any(
        "used LLM fallback prediction" in warning
        for warning in body["warnings"]
    )


def test_predict_with_retrieved_literature_context(
    api_client, registered_user, fake_externals, monkeypatch
):
    def fake_pdf_upload(state, user_id=None, service=None):
        return {
            "pdf_ingested": True,
            "external_doc_available": True,
            "document_ids": ["doc-checksum-1"],
            "db_document_ids": ["00000000-0000-0000-0000-000000000001"],
            "ingestion_results": [
                {
                    "path": "fake.pdf",
                    "success": True,
                    "document_id": "doc-checksum-1",
                    "db_document_id": "00000000-0000-0000-0000-000000000001",
                    "chunks_created": 1,
                }
            ],
            "warnings": [],
        }

    def fake_retrieve(
        query, k=30, metadata_filter=None, user_id=None, document_ids=None
    ):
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


def _create_completed_document(test_engine, user_id, checksum, filename="paper.pdf"):
    from uuid import uuid4

    with test_engine.begin() as conn:
        document_id = conn.execute(
            insert(Document).values(
                user_id=UUID(user_id),
                filename=filename,
                object_key=f"test/{uuid4().hex}/{filename}",
                file_size_bytes=1024,
                mime_type="application/pdf",
                total_pages=1,
                chunk_count=2,
                ingestion_status="completed",
                indexing_status="indexed",
                indexing_version="v1",
                embedding_model="BAAI/bge-small-en-v1.5",
                embedding_model_revision="bge-small-en-v1.5-v1",
                embedding_dimension=384,
                deletion_status="active",
                checksum_sha256=checksum,
                chroma_collection="test",
                bm25_indexed=True,
            ).returning(Document.id)
        ).scalar_one()
    return document_id


def test_predict_accepts_owned_completed_document_id(
    api_client, registered_user, fake_externals, test_engine, monkeypatch
):
    checksum = "owned-document-checksum"
    document_id = _create_completed_document(
        test_engine, registered_user["user_id"], checksum
    )
    captured_filters = []

    def fake_retrieve(query, k=30, metadata_filter=None, **kwargs):
        captured_filters.append(
            {"metadata_filter": metadata_filter, **kwargs}
        )
        return [
            {
                "chunk_id": "owned-chunk",
                "content": "DMF favors SN2 substitution.",
                "metadata": {
                    "pdf_name": "paper.pdf",
                    "page": 0,
                    "document_id": checksum,
                },
                "rrf_score": 0.04,
                "rank": 1,
                "dense_rank": 1,
                "bm25_rank": 1,
            }
        ]

    def fail_ingestion(*args, **kwargs):
        raise AssertionError("pdf_context ingestion should not run")

    monkeypatch.setattr(routes, "pdf_upload", fail_ingestion)
    monkeypatch.setattr(
        "agents.retriever.hybrid_retrieve_context", fake_retrieve
    )
    monkeypatch.setattr(
        "agents.retriever.rerank_candidates",
        lambda query, candidates, top_k=8: candidates[:top_k],
    )

    # Create a key with predict + documents:read scope for prediction with documents
    doc_key = api_client.post(
        "/auth/api-keys",
        headers=registered_user["headers"],
        json={"name": "doc-reader", "scopes": ["predict", "documents:read"]},
    )
    assert doc_key.status_code == 200, doc_key.text
    doc_headers = {"X-API-Key": doc_key.json()["api_key"]}

    response = api_client.post(
        "/predict",
        headers=doc_headers,
        json={
            "reactants": "CCO",
            "mechanism": "Oxidation",
            "document_ids": [str(document_id)],
        },
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is True
    assert body["metadata"]["document_ids"] == [checksum]
    assert body["metadata"]["ingestion_results"][0]["reused"] is True
    assert body["metadata"]["ingestion_results"][0]["db_document_id"] == str(
        document_id
    )
    assert captured_filters == [
        {
            "metadata_filter": {
                "document_id": {"$in": [str(document_id)]}
            },
            "user_id": registered_user["user_id"],
            "document_ids": [str(document_id)],
        }
    ]


def test_predict_rejects_another_users_document_id(
    api_client, registered_user, fake_externals, test_engine
):
    # Create a second user whose document we'll try to access
    other = api_client.post(
        "/auth/register",
        json={
            "email": f"other_{uuid4().hex[:12]}@example.com",
            "password": "SecurePass123!",
        },
    ).json()
    other_document_id = _create_completed_document(
        test_engine, other["user"]["id"], "other-document-checksum"
    )

    # registered_user now has only ["predict"] scope; document_ids require
    # documents:read. Create a key with both scopes for user A to try to
    # access user B's document.
    cross_doc_key = api_client.post(
        "/auth/api-keys",
        headers=registered_user["headers"],
        json={"name": "cross-doc-reader", "scopes": ["predict", "documents:read"]},
    )
    assert cross_doc_key.status_code == 200, cross_doc_key.text
    cross_doc_headers = {"X-API-Key": cross_doc_key.json()["api_key"]}

    response = api_client.post(
        "/predict",
        headers=cross_doc_headers,
        json={
            "reactants": "CCO",
            "mechanism": "Oxidation",
            "document_ids": [str(other_document_id)],
        },
    )

    # User A cannot access user B's document - should return 404
    assert response.status_code == 404
    body = response.json()
    assert body["error"]["code"] == "not_found"
    assert "Document not found" in body["error"]["message"]


def test_predict_document_ids_require_documents_read_scope(
    api_client, registered_user, fake_externals, test_engine
):
    document_id = _create_completed_document(
        test_engine, registered_user["user_id"], "scope-document-checksum"
    )
    predict_only = api_client.post(
        "/auth/api-keys",
        headers=registered_user["headers"],
        json={"name": "predict-only-documents", "scopes": ["predict"]},
    ).json()["api_key"]

    response = api_client.post(
        "/predict",
        headers={"X-API-Key": predict_only},
        json={
            "reactants": "CCO",
            "mechanism": "Oxidation",
            "document_ids": [str(document_id)],
        },
    )

    assert response.status_code == 403
    body = response.json()
    assert body["error"]["code"] == "forbidden"
    assert "documents:read" in body["error"]["message"]


def test_predict_rejects_legacy_pdf_path_outside_allowed_roots(
    api_client, registered_user, fake_externals, tmp_path
):
    outside_pdf = tmp_path / "outside.pdf"
    outside_pdf.write_bytes(b"%PDF-1.4\n")

    response = api_client.post(
        "/predict",
        headers=registered_user["headers"],
        json={
            "reactants": "CCO",
            "mechanism": "Oxidation",
            "pdf_context": [str(outside_pdf)],
        },
    )

    assert response.status_code == 400
    body = response.json()
    assert body["error"]["code"] == "bad_request"
    assert "PDF_CONTEXT_ALLOWED_ROOTS" in body["error"]["message"]


def test_predict_rejects_non_pdf_legacy_context(
    api_client, registered_user, fake_externals
):
    response = api_client.post(
        "/predict",
        headers=registered_user["headers"],
        json={
            "reactants": "CCO",
            "mechanism": "Oxidation",
            "pdf_context": ["notes.txt"],
        },
    )

    assert response.status_code == 400
    body = response.json()
    assert body["error"]["code"] == "bad_request"
    assert "must be PDF files" in body["error"]["message"]
