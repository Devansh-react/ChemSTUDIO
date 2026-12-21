"""End-to-end application scenarios.

The suite exercises the real API, test database, PDF ingestion, Chroma/BM25
retrieval, workflow orchestration, retries, persistence, and user isolation.
The remote reaction model and LLM verification calls are replaced with
deterministic fakes so every success and failure path is controllable.
Remote chemistry accuracy is intentionally out of scope.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from pypdf import PdfReader, PdfWriter
from sqlalchemy import text

import api.routes as routes
from database.database import Database
from database.service import DatabaseService
from services import pdf_inestion_services as ingestion
from tools.prediction.Rxn_predict_tool import (
    PredictionAPIError,
    ReactionPredictor,
)


ROOT = Path(__file__).parents[1]
PDF_FIXTURE = ROOT / "test_literature.pdf"
VARIANT_PDF = ROOT / "test-results" / "e2e_variant.pdf"
FAKE_DOCUMENT_ID = "e2e-document-checksum"
FAKE_DB_DOCUMENT_ID = "00000000-0000-0000-0000-0000000000e2"
PCC_SMILES = "[O-][Cr](=O)(=O)Cl.[nH+]1ccccc1"


def _llm_response(content: str = "0.9") -> SimpleNamespace:
    return SimpleNamespace(content=content)


class _FakePredictor:
    confidence = 0.92
    product = "CC=O"

    def __init__(self, request):
        self.request = request

    def predict(self):
        reactants = (
            self.request.get("original_smiles")
            or self.request.get("canonical_smiles")
            or ""
        )
        prediction = "CCC#N" if "Br" in reactants else self.product
        return {
            "success": True,
            "prediction": prediction,
            "confidence": self.confidence,
            "mechanism": self.request.get("mechanism"),
            "prediction_metadata": {
                "model": "fake-predictor",
                "version": "test",
                "timestamp": "2026-01-01T00:00:00",
                "used_external_context": bool(
                    self.request.get("retrieved_context")
                ),
                "conditions_provided": bool(self.request.get("conditions")),
                "model_reactants": (
                    self.request.get("original_smiles")
                    or self.request.get("canonical_smiles")
                ),
                "resolved_reagents": [],
            },
        }

    def close(self):
        pass


class _FailingPredictor(_FakePredictor):
    def predict(self):
        raise PredictionAPIError("simulated prediction timeout")


class _LowConfidencePredictor(_FakePredictor):
    confidence = 0.10


class _WrongProductPredictor(_FakePredictor):
    def predict(self):
        result = super().predict()
        result["prediction"] = "COc1ccc(O)cc1"
        result["prediction_metadata"]["model_reactants"] = "CCO"
        result["prediction_metadata"]["resolved_reagents"] = [PCC_SMILES]
        return result


class _OfflinePredictor(ReactionPredictor):
    payloads: list[dict] = []

    def call_model(self, payload):
        type(self).payloads.append(dict(payload))
        mechanism = payload.get("mechanism") or ""
        return {
            "success": True,
            "prediction": "CCC#N" if "SN2" in mechanism else "CC=O",
            "confidence": 0.90,
        }


def _fake_pdf_upload(state, user_id=None, service=None):
    return {
        "pdf_ingested": True,
        "external_doc_available": True,
        "document_ids": [FAKE_DOCUMENT_ID],
        "db_document_ids": [FAKE_DB_DOCUMENT_ID],
        "ingestion_results": [
            {
                "path": "fake.pdf",
                "success": True,
                "document_id": FAKE_DOCUMENT_ID,
                "db_document_id": FAKE_DB_DOCUMENT_ID,
                "chunks_created": 1,
            }
        ],
        "warnings": [],
    }


def _fake_retrieve(query, k=30, metadata_filter=None, **kwargs):
    return [
        {
            "chunk_id": "e2e-chunk-1",
            "content": "Polar aprotic solvents like DMF favor SN2 reactions.",
            "metadata": {
                "pdf_name": "test_literature.pdf",
                "page": 0,
                "document_id": FAKE_DOCUMENT_ID,
            },
            "rrf_score": 0.03,
            "rank": 1,
            "dense_rank": 1,
            "bm25_rank": 1,
        }
    ]


def _fake_rerank(query, candidates, top_k=8):
    return candidates[:top_k]


def _register_user(api_client, prefix: str = "e2e") -> dict:
    email = f"{prefix}_{uuid4().hex[:12]}@example.com"
    password = "SecurePass123!"
    response = api_client.post(
        "/auth/register",
        json={"email": email, "password": password},
    )
    assert response.status_code == 201, response.text
    payload = response.json()
    return {
        "email": email,
        "password": password,
        "user_id": payload["user"]["id"],
        "headers": {"X-API-Key": payload["api_key"]["api_key"]},
    }


def _predict(
    api_client,
    user: dict,
    reactants: str,
    mechanism: str,
    conditions: dict | None = None,
    pdf_context: list[str] | None = None,
):
    payload = {
        "reactants": reactants,
        "mechanism": mechanism,
        "conditions": conditions or {},
    }
    if pdf_context is not None:
        payload["pdf_context"] = pdf_context
    return api_client.post(
        "/predict",
        headers=user["headers"],
        json=payload,
    )


def _latest_run(engine, user_id: str, smiles: str):
    with engine.connect() as conn:
        return conn.execute(
            text(
                "SELECT id, status FROM workflow_runs "
                "WHERE user_id = :user_id AND smiles = :smiles "
                "ORDER BY created_at DESC LIMIT 1"
            ),
            {"user_id": UUID(user_id), "smiles": smiles},
        ).one()


def _ensure_variant_pdf() -> Path:
    if VARIANT_PDF.exists():
        try:
            extracted = "".join(
                (page.extract_text() or "")
                for page in PdfReader(str(VARIANT_PDF)).pages
            )
            if "SN2" in extracted and "DMF" in extracted:
                return VARIANT_PDF
        except Exception:
            pass

    VARIANT_PDF.parent.mkdir(parents=True, exist_ok=True)
    reader = PdfReader(str(PDF_FIXTURE))
    writer = PdfWriter()
    for page in reader.pages:
        writer.add_page(page)
    writer.add_metadata(
        {"/Title": "E2E isolation variant", "/Producer": "e2e-suite"}
    )
    with VARIANT_PDF.open("wb") as handle:
        writer.write(handle)
    return VARIANT_PDF


@pytest.fixture
def db_env(monkeypatch, test_database_url):
    monkeypatch.setattr(routes, "Database", lambda: Database(test_database_url))


@pytest.fixture
def fake_llm(monkeypatch):
    monkeypatch.setenv("ENABLE_LLM_PREDICTION_FALLBACK", "0")
    monkeypatch.setattr(
        "tools.verification.Context_verifier.call_llm",
        lambda prompt: _llm_response("0.9"),
    )
    monkeypatch.setattr(
        "tools.verification.mechaism_verifier.call_llm",
        lambda prompt: _llm_response("0.9"),
    )
    monkeypatch.setattr(
        "agents.explainer.call_llm",
        lambda prompt: _llm_response("Mock explanation report."),
    )


@pytest.fixture
def fake_model(monkeypatch):
    monkeypatch.setattr("agents.predictor.ReactionPredictor", _FakePredictor)


@pytest.fixture
def fake_rag(monkeypatch):
    monkeypatch.setattr(routes, "pdf_upload", _fake_pdf_upload)
    monkeypatch.setattr(
        "agents.retriever.hybrid_retrieve_context", _fake_retrieve
    )
    monkeypatch.setattr("agents.retriever.rerank_candidates", _fake_rerank)


@pytest.fixture
def real_pdf(monkeypatch, test_database_url):
    db = Database(test_database_url)
    db.initialize()
    monkeypatch.setattr(ingestion, "db_service", DatabaseService(db))
    monkeypatch.setattr(
        "agents.retriever.rerank_candidates",
        lambda query, candidates, top_k=8: candidates[:top_k],
    )
    return db


def test_health_endpoint(api_client):
    response = api_client.get("/")

    assert response.status_code == 200
    assert response.json()["message"] == "Chem Process Studio API Running"


def test_register_login_and_me(api_client):
    user = _register_user(api_client, "e2e_auth")

    me = api_client.get("/auth/me", headers=user["headers"])
    assert me.status_code == 200
    assert me.json()["email"] == user["email"]

    login = api_client.post(
        "/auth/login",
        json={"email": user["email"], "password": user["password"]},
    )
    assert login.status_code == 200
    login_key = login.json()["api_key"]["api_key"]
    assert (
        api_client.get(
            "/auth/me", headers={"X-API-Key": login_key}
        ).status_code
        == 200
    )


def test_duplicate_registration_is_rejected(api_client):
    user = _register_user(api_client, "e2e_dup")

    response = api_client.post(
        "/auth/register",
        json={"email": user["email"], "password": user["password"]},
    )

    assert response.status_code == 409


def test_login_rejects_bad_credentials(api_client):
    user = _register_user(api_client, "e2e_badlogin")

    assert (
        api_client.post(
            "/auth/login",
            json={"email": user["email"], "password": "wrong-password"},
        ).status_code
        == 401
    )
    assert (
        api_client.post(
            "/auth/login",
            json={
                "email": f"missing_{uuid4().hex[:8]}@example.com",
                "password": user["password"],
            },
        ).status_code
        == 401
    )


def test_predict_requires_valid_active_key(api_client):
    payload = {"reactants": "CCO", "mechanism": "Oxidation"}

    assert api_client.post("/predict", json=payload).status_code == 401
    assert (
        api_client.post(
            "/predict",
            headers={"X-API-Key": "invalid-key"},
            json=payload,
        ).status_code
        == 401
    )

    user = _register_user(api_client, "e2e_keys")
    created = api_client.post(
        "/auth/api-keys",
        headers=user["headers"],
        json={"name": "revoke-me", "scopes": ["predict"]},
    )
    assert created.status_code == 200
    created_key = created.json()
    assert (
        api_client.delete(
            f"/auth/api-keys/{created_key['key_prefix']}",
            headers=user["headers"],
        ).status_code
        == 200
    )
    assert (
        api_client.post(
            "/predict",
            headers={"X-API-Key": created_key["api_key"]},
            json=payload,
        ).status_code
        == 403
    )


def test_logout_revokes_only_the_current_key(api_client):
    user = _register_user(api_client, "e2e_logout")
    second = api_client.post(
        "/auth/api-keys",
        headers=user["headers"],
        json={"name": "second", "scopes": ["predict"]},
    ).json()["api_key"]

    logout = api_client.post("/auth/logout", headers=user["headers"])
    assert logout.status_code == 200
    assert "Current API key revoked" in logout.json()["message"]
    assert api_client.get("/auth/me", headers=user["headers"]).status_code == 403
    assert (
        api_client.get(
            "/auth/me", headers={"X-API-Key": second}
        ).status_code
        == 200
    )


def test_predict_requires_predict_scope(api_client):
    user = _register_user(api_client, "e2e_scope")
    created = api_client.post(
        "/auth/api-keys",
        headers=user["headers"],
        json={"name": "validate-only", "scopes": ["validate"]},
    )
    assert created.status_code == 200

    response = api_client.post(
        "/predict",
        headers={"X-API-Key": created.json()["api_key"]},
        json={"reactants": "CCO", "mechanism": "Oxidation"},
    )

    assert response.status_code == 403


def test_valid_input_is_canonicalized_before_prediction(
    api_client, db_env, fake_llm, fake_model, fake_rag, test_engine
):
    user = _register_user(api_client, "e2e_canon")

    response = _predict(
        api_client,
        user,
        "OCC",
        "Oxidation",
        pdf_context=["fake.pdf"],
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is True, body["warnings"]
    assert body["prediction"] == "CC=O"

    run = _latest_run(test_engine, user["user_id"], "OCC")
    with test_engine.connect() as conn:
        canonical = conn.execute(
            text(
                "SELECT input_state ->> 'canonical_smiles' "
                "FROM workflow_steps "
                "WHERE workflow_run_id = :run_id "
                "AND agent_name = 'predictor' "
                "ORDER BY step_number LIMIT 1"
            ),
            {"run_id": run.id},
        ).scalar_one()
    assert canonical == "CCO"


def test_multi_component_sn2_input_is_accepted(
    api_client, db_env, fake_llm, fake_model, fake_rag
):
    user = _register_user(api_client, "e2e_sn2")

    response = _predict(
        api_client,
        user,
        "CCBr.[Na+].[C-]#N",
        "SN2",
        conditions={"solvent": "DMF"},
        pdf_context=["fake.pdf"],
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is True, body["warnings"]
    assert body["prediction"] == "CCC#N"


def test_invalid_smiles_fails_gracefully(api_client, db_env):
    user = _register_user(api_client, "e2e_invalid")

    response = _predict(api_client, user, "not a smiles", "SN2")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is False
    assert body["prediction"] is None
    assert any("Invalid SMILES" in warning for warning in body["warnings"])


def test_radical_empty_and_missing_inputs_are_rejected(
    api_client, db_env, fake_llm, fake_model, fake_rag
):
    user = _register_user(api_client, "e2e_input")

    for smiles in ("[CH3]", ""):
        response = _predict(api_client, user, smiles, "SN2")
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["success"] is False
        assert body["prediction"] is None
        assert body["warnings"]

    missing_reactants = api_client.post(
        "/predict",
        headers=user["headers"],
        json={"mechanism": "SN2"},
    )
    assert missing_reactants.status_code == 422

    # Mechanism is optional: the same request is accepted and no mechanism is
    # inferred when the client omits it.
    missing_mechanism = api_client.post(
        "/predict",
        headers=user["headers"],
        json={
            "reactants": "CCO",
            "conditions": {},
            "pdf_context": ["fake.pdf"],
        },
    )
    assert missing_mechanism.status_code == 200, missing_mechanism.text
    body = missing_mechanism.json()
    assert body["success"] is True, body["warnings"]
    assert body["prediction"] == "CC=O"
    assert body["mechanism"] is None


def test_prediction_happy_path_contract(
    api_client, db_env, fake_llm, fake_model, fake_rag
):
    user = _register_user(api_client, "e2e_happy")

    response = _predict(
        api_client,
        user,
        "CCO",
        "Oxidation",
        conditions={"temperature": "25 C"},
        pdf_context=["fake.pdf"],
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is True, body["warnings"]
    assert body["prediction"] == "CC=O"
    assert body["mechanism"] == "Oxidation"
    assert body["explanation"] == "Mock explanation report."
    assert body["verification"]["results"] == {
        "product_validation": True,
        "retrieved_context_validation": True,
        "mechanism_validation": True,
    }
    assert body["verification"]["scores"]["mechanism_score"] == pytest.approx(
        0.9
    )
    assert body["verification"]["scores"]["context_score"] == pytest.approx(0.9)
    assert body["metadata"]["document_ids"] == [FAKE_DOCUMENT_ID]
    assert body["metadata"]["ingestion_results"][0]["success"] is True
    assert (
        body["metadata"]["retrieved_context"][0]["source"]
        == "test_literature.pdf"
    )
    assert body["metadata"]["model"] == "fake-predictor"
    assert isinstance(body["warnings"], list)


def test_remote_model_failure_is_graceful(
    api_client,
    db_env,
    fake_llm,
    fake_rag,
    test_engine,
    monkeypatch,
):
    monkeypatch.setattr(
        "agents.predictor.ReactionPredictor", _FailingPredictor
    )
    user = _register_user(api_client, "e2e_model_fail")

    response = _predict(
        api_client,
        user,
        "CCO",
        "Oxidation",
        pdf_context=["fake.pdf"],
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is False
    assert body["prediction"] is None
    assert any(
        "Prediction service unavailable" in warning
        for warning in body["warnings"]
    )

    run = _latest_run(test_engine, user["user_id"], "CCO")
    assert run.status == "failed"


def test_low_confidence_retries_are_bounded_and_reviewed_once(
    api_client,
    db_env,
    fake_llm,
    fake_rag,
    test_engine,
    monkeypatch,
):
    monkeypatch.setattr(
        "agents.predictor.ReactionPredictor", _LowConfidencePredictor
    )
    user = _register_user(api_client, "e2e_low_conf")

    response = _predict(
        api_client,
        user,
        "CCO",
        "Oxidation",
        pdf_context=["fake.pdf"],
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is True, body["warnings"]
    review_warnings = [
        warning
        for warning in body["warnings"]
        if "Human review recommended: low_confidence" in warning
    ]
    assert len(review_warnings) == 1

    run = _latest_run(test_engine, user["user_id"], "CCO")
    with test_engine.connect() as conn:
        attempts = conn.execute(
            text(
                "SELECT attempt_no FROM predictions "
                "WHERE workflow_run_id = :run_id ORDER BY attempt_no"
            ),
            {"run_id": run.id},
        ).scalars().all()
    assert attempts == [1, 2, 3, 4]


def test_invalid_remote_product_uses_validated_llm_fallback(
    api_client, db_env, fake_llm, fake_rag, monkeypatch
):
    monkeypatch.setenv("ENABLE_LLM_PREDICTION_FALLBACK", "1")
    monkeypatch.setattr(
        "agents.predictor.ReactionPredictor", _WrongProductPredictor
    )
    monkeypatch.setattr(
        "agents.predictor.call_llm",
        lambda prompt: _llm_response("CC=O"),
    )
    user = _register_user(api_client, "e2e_fallback")

    response = _predict(
        api_client,
        user,
        "CCO",
        "Oxidation",
        conditions={"oxidant": "PCC"},
        pdf_context=["fake.pdf"],
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is True, body["warnings"]
    assert body["prediction"] == "CC=O"
    assert body["verification"]["results"]["product_validation"] is True
    assert any(
        "used LLM fallback prediction" in warning
        for warning in body["warnings"]
    )
    assert "LLM fallback" in body["metadata"]["model"]
    assert body["metadata"]["model_reactants"] == "CCO"
    assert body["metadata"]["resolved_reagents"] == [PCC_SMILES]


def test_rejected_product_without_fallback_is_persisted_as_failure(
    api_client,
    db_env,
    fake_llm,
    fake_rag,
    test_engine,
    monkeypatch,
):
    monkeypatch.setenv("ENABLE_LLM_PREDICTION_FALLBACK", "1")
    monkeypatch.setattr(
        "agents.predictor.ReactionPredictor", _WrongProductPredictor
    )

    def broken_llm(prompt):
        raise RuntimeError("LLM unavailable")

    monkeypatch.setattr("agents.predictor.call_llm", broken_llm)
    user = _register_user(api_client, "e2e_rejected")

    response = _predict(
        api_client,
        user,
        "CCO",
        "Oxidation",
        conditions={"oxidant": "PCC"},
        pdf_context=["fake.pdf"],
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is False
    assert body["prediction"] == "COc1ccc(O)cc1"
    assert body["verification"]["results"]["product_validation"] is False
    assert any(
        "Remote model output failed validation" in warning
        for warning in body["warnings"]
    )
    review_warnings = [
        warning
        for warning in body["warnings"]
        if "Human review recommended: product_validation_failed" in warning
    ]
    assert len(review_warnings) == 1

    run = _latest_run(test_engine, user["user_id"], "CCO")
    with test_engine.connect() as conn:
        attempts = conn.execute(
            text(
                "SELECT attempt_no FROM predictions "
                "WHERE workflow_run_id = :run_id ORDER BY attempt_no"
            ),
            {"run_id": run.id},
        ).scalars().all()
    assert attempts == [1, 2, 3, 4]


def test_reagent_names_are_resolved_into_model_reactants(
    api_client, db_env, fake_llm, fake_rag, monkeypatch
):
    monkeypatch.setenv("MODEL_ENDPOINT", "https://example.invalid")
    monkeypatch.setenv("REAGENT_RESOLVER_PUBCHEM", "0")
    monkeypatch.setattr(
        "agents.predictor.ReactionPredictor", _OfflinePredictor
    )
    user = _register_user(api_client, "e2e_reagents")

    _OfflinePredictor.payloads = []
    oxidation = _predict(
        api_client,
        user,
        "CCO",
        "Oxidation",
        conditions={"oxidant": "PCC"},
        pdf_context=["fake.pdf"],
    )
    assert oxidation.status_code == 200, oxidation.text
    oxidation_body = oxidation.json()
    assert oxidation_body["success"] is True, oxidation_body["warnings"]
    assert _OfflinePredictor.payloads[0]["reactants"].count("Cr") >= 1
    assert oxidation_body["metadata"]["resolved_reagents"]
    assert "Cr" in oxidation_body["metadata"]["model_reactants"]

    _OfflinePredictor.payloads = []
    substitution = _predict(
        api_client,
        user,
        "CCBr.[Na+].[C-]#N",
        "SN2",
        conditions={"reagents": "NaCN", "solvent": "DMF"},
        pdf_context=["fake.pdf"],
    )
    assert substitution.status_code == 200, substitution.text
    substitution_body = substitution.json()
    assert substitution_body["success"] is True, substitution_body["warnings"]
    assert "[Na+]" in _OfflinePredictor.payloads[0]["reactants"]
    assert any(
        "Na" in smiles or "C#" in smiles
        for smiles in substitution_body["metadata"]["resolved_reagents"]
    )

    _OfflinePredictor.payloads = []
    unknown = _predict(
        api_client,
        user,
        "CCO",
        "Oxidation",
        conditions={"reagents": "Unobtainium-X"},
        pdf_context=["fake.pdf"],
    )
    assert unknown.status_code == 200, unknown.text
    unknown_body = unknown.json()
    assert unknown_body["success"] is True, unknown_body["warnings"]
    assert unknown_body["metadata"]["resolved_reagents"] == []


def test_pdf_ingestion_persists_and_retrieval_is_cited(
    api_client, db_env, fake_llm, fake_model, real_pdf, test_engine
):
    user = _register_user(api_client, "e2e_pdf")

    response = _predict(
        api_client,
        user,
        "CCBr.[Na+].[C-]#N",
        "SN2",
        conditions={"solvent": "DMF"},
        pdf_context=[str(PDF_FIXTURE)],
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is True, body["warnings"]

    ingestion_result = body["metadata"]["ingestion_results"][0]
    assert ingestion_result["success"] is True
    assert ingestion_result["chunks_created"] > 0
    checksum = ingestion_result["document_id"]
    db_document_id = ingestion_result["db_document_id"]
    assert body["metadata"]["document_ids"] == [checksum]

    with test_engine.connect() as conn:
        document = conn.execute(
            text(
                "SELECT ingestion_status, chunk_count FROM documents "
                "WHERE id = :document_id"
            ),
            {"document_id": UUID(db_document_id)},
        ).one()
        chunk_rows = conn.execute(
            text(
                "SELECT count(*) FROM document_chunks "
                "WHERE document_id = :document_id"
            ),
            {"document_id": UUID(db_document_id)},
        ).scalar_one()

    assert document.ingestion_status == "completed"
    assert document.chunk_count > 0
    assert chunk_rows > 0

    retrieved = body["metadata"]["retrieved_context"]
    assert retrieved
    assert all(
        context["metadata"]["document_id"] == checksum
        for context in retrieved
    )
    assert any(
        context["source"] == PDF_FIXTURE.name
        and context["page"] == 0
        and ("SN2" in context["content"] or "DMF" in context["content"])
        for context in retrieved
    )
    assert (
        body["verification"]["results"]["retrieved_context_validation"]
        is True
    )


def test_reingesting_same_pdf_is_idempotent(
    api_client, db_env, fake_llm, fake_model, real_pdf, test_engine
):
    user = _register_user(api_client, "e2e_reingest")

    first = _predict(
        api_client,
        user,
        "CCBr.[Na+].[C-]#N",
        "SN2",
        conditions={"solvent": "DMF"},
        pdf_context=[str(PDF_FIXTURE)],
    )
    second = _predict(
        api_client,
        user,
        "CCBr.[Na+].[C-]#N",
        "SN2",
        conditions={"solvent": "DMF"},
        pdf_context=[str(PDF_FIXTURE)],
    )

    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    first_body = first.json()
    second_body = second.json()
    assert first_body["success"] is True, first_body["warnings"]
    assert second_body["success"] is True, second_body["warnings"]

    ingestion_result = first_body["metadata"]["ingestion_results"][0]
    checksum = ingestion_result["document_id"]
    db_document_id = UUID(ingestion_result["db_document_id"])

    with test_engine.connect() as conn:
        document_count = conn.execute(
            text(
                "SELECT count(*) FROM documents "
                "WHERE user_id = :user_id AND checksum_sha256 = :checksum"
            ),
            {"user_id": UUID(user["user_id"]), "checksum": checksum},
        ).scalar_one()
        chunk_rows = conn.execute(
            text(
                "SELECT count(*) FROM document_chunks "
                "WHERE document_id = :document_id"
            ),
            {"document_id": db_document_id},
        ).scalar_one()

    assert document_count == 1
    assert chunk_rows > 0
    assert second_body["metadata"]["document_ids"] == [checksum]


def test_same_pdf_for_two_users_creates_separate_documents(
    api_client, db_env, fake_llm, fake_model, real_pdf, test_engine
):
    first_user = _register_user(api_client, "e2e_pdf_a")
    second_user = _register_user(api_client, "e2e_pdf_b")

    first = _predict(
        api_client,
        first_user,
        "CCBr.[Na+].[C-]#N",
        "SN2",
        conditions={"solvent": "DMF"},
        pdf_context=[str(PDF_FIXTURE)],
    )
    second = _predict(
        api_client,
        second_user,
        "CCBr.[Na+].[C-]#N",
        "SN2",
        conditions={"solvent": "DMF"},
        pdf_context=[str(PDF_FIXTURE)],
    )

    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    first_body = first.json()
    second_body = second.json()
    assert first_body["success"] is True, first_body["warnings"]
    assert second_body["success"] is True, second_body["warnings"]

    checksum = first_body["metadata"]["ingestion_results"][0]["document_id"]
    assert second_body["metadata"]["document_ids"] == [checksum]

    with test_engine.connect() as conn:
        documents = conn.execute(
            text(
                "SELECT d.id, count(c.id) AS chunk_rows "
                "FROM documents d "
                "LEFT JOIN document_chunks c ON c.document_id = d.id "
                "WHERE d.user_id IN (:first_user, :second_user) "
                "GROUP BY d.id"
            ),
            {
                "first_user": UUID(first_user["user_id"]),
                "second_user": UUID(second_user["user_id"]),
            },
        ).all()

    assert len(documents) == 2
    assert all(document.chunk_rows > 0 for document in documents)


def test_retrieval_is_scoped_to_the_users_document(
    api_client, db_env, fake_llm, fake_model, real_pdf
):
    variant = _ensure_variant_pdf()
    first_user = _register_user(api_client, "e2e_scope_a")
    second_user = _register_user(api_client, "e2e_scope_b")

    first = _predict(
        api_client,
        first_user,
        "CCBr.[Na+].[C-]#N",
        "SN2",
        conditions={"solvent": "DMF"},
        pdf_context=[str(PDF_FIXTURE)],
    )
    second = _predict(
        api_client,
        second_user,
        "CCBr.[Na+].[C-]#N",
        "SN2",
        conditions={"solvent": "DMF"},
        pdf_context=[str(variant)],
    )

    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    first_body = first.json()
    second_body = second.json()
    assert first_body["success"] is True, first_body["warnings"]
    assert second_body["success"] is True, second_body["warnings"]

    first_checksum = first_body["metadata"]["ingestion_results"][0][
        "document_id"
    ]
    second_checksum = second_body["metadata"]["ingestion_results"][0][
        "document_id"
    ]
    assert first_checksum != second_checksum
    assert first_body["metadata"]["document_ids"] == [first_checksum]
    assert second_body["metadata"]["document_ids"] == [second_checksum]

    assert first_body["metadata"]["retrieved_context"]
    assert second_body["metadata"]["retrieved_context"]
    assert all(
        context["metadata"]["document_id"] == first_checksum
        for context in first_body["metadata"]["retrieved_context"]
    )
    assert all(
        context["metadata"]["document_id"] == second_checksum
        for context in second_body["metadata"]["retrieved_context"]
    )


def test_corrupt_and_missing_pdfs_do_not_break_prediction(
    api_client, db_env, fake_llm, fake_model, real_pdf, tmp_path, monkeypatch
):
    monkeypatch.setenv("PDF_CONTEXT_ALLOWED_ROOTS", str(tmp_path))
    corrupt = tmp_path / "corrupt.pdf"
    corrupt.write_bytes(b"not a pdf")
    missing = tmp_path / "missing.pdf"
    user = _register_user(api_client, "e2e_bad_pdf")

    response = _predict(
        api_client,
        user,
        "CCBr.[Na+].[C-]#N",
        "SN2",
        conditions={"solvent": "DMF"},
        pdf_context=[str(corrupt), str(missing)],
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is True, body["warnings"]
    results = body["metadata"]["ingestion_results"]
    assert len(results) == 2
    assert all(result["success"] is False for result in results)
    assert any(
        "Could not ingest" in warning for warning in body["warnings"]
    )
    assert body["metadata"]["document_ids"] == []


def test_prediction_without_pdf_completes_without_context(
    api_client, db_env, fake_llm, fake_model
):
    user = _register_user(api_client, "e2e_no_pdf")

    response = _predict(api_client, user, "CCO", "Oxidation")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is True, body["warnings"]
    assert body["metadata"]["retrieved_context"] == []
    assert body["metadata"]["document_ids"] == []
    assert (
        body["verification"]["results"]["retrieved_context_validation"]
        is False
    )


def test_hybrid_retrieval_ranks_relevant_fixture_chunk(
    api_client, db_env, fake_llm, fake_model, real_pdf
):
    from tools.retrieval.RAG_tool import hybrid_retrieve_context

    user = _register_user(api_client, "e2e_retrieval")
    response = _predict(
        api_client,
        user,
        "CCBr.[Na+].[C-]#N",
        "SN2",
        conditions={"solvent": "DMF"},
        pdf_context=[str(PDF_FIXTURE)],
    )
    assert response.status_code == 200, response.text
    ingestion_result = response.json()["metadata"]["ingestion_results"][0]
    checksum = ingestion_result["document_id"]
    db_document_id = ingestion_result["db_document_id"]

    candidates = hybrid_retrieve_context(
        query="SN2 polar aprotic solvent DMF nucleophilic substitution",
        k=30,
        user_id=user["user_id"],
        document_ids=[db_document_id],
    )

    assert candidates
    assert any(
        "SN2" in candidate["content"] or "DMF" in candidate["content"]
        for candidate in candidates[:3]
    )
    assert any(
        candidate.get("dense_rank") is not None
        for candidate in candidates
    )
    assert any(
        candidate.get("bm25_rank") is not None
        for candidate in candidates
    )

    unrelated = hybrid_retrieve_context(
        query="Diels-Alder cycloaddition of butadiene",
        k=10,
        user_id=user["user_id"],
        document_ids=[db_document_id],
    )
    assert all(
        candidate["metadata"]["document_id"] == checksum
        for candidate in unrelated
    )


def test_reranker_failure_falls_back_to_rrf(
    api_client,
    db_env,
    fake_llm,
    fake_model,
    real_pdf,
    monkeypatch,
):
    def broken_rerank(query, candidates, top_k=8):
        raise RuntimeError("reranker offline")

    monkeypatch.setattr("agents.retriever.rerank_candidates", broken_rerank)
    user = _register_user(api_client, "e2e_reranker")

    response = _predict(
        api_client,
        user,
        "CCBr.[Na+].[C-]#N",
        "SN2",
        conditions={"solvent": "DMF"},
        pdf_context=[str(PDF_FIXTURE)],
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is True, body["warnings"]
    assert body["metadata"]["retrieved_context"]
    assert any(
        "Reranker unavailable" in warning for warning in body["warnings"]
    )


def test_successful_run_persists_steps_and_prediction(
    api_client, db_env, fake_llm, fake_model, fake_rag, test_engine
):
    user = _register_user(api_client, "e2e_persist")

    response = _predict(
        api_client,
        user,
        "CCO",
        "Oxidation",
        pdf_context=["fake.pdf"],
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is True, body["warnings"]

    run = _latest_run(test_engine, user["user_id"], "CCO")
    assert run.status == "completed"

    with test_engine.connect() as conn:
        step_count = conn.execute(
            text(
                "SELECT count(*) FROM workflow_steps "
                "WHERE workflow_run_id = :run_id"
            ),
            {"run_id": run.id},
        ).scalar_one()
        prediction = conn.execute(
            text(
                "SELECT attempt_no, prediction, confidence FROM predictions "
                "WHERE workflow_run_id = :run_id "
                "ORDER BY attempt_no DESC LIMIT 1"
            ),
            {"run_id": run.id},
        ).one()

    assert step_count >= 6
    assert prediction.attempt_no == 1
    assert prediction.prediction == "CC=O"
    assert float(prediction.confidence) == pytest.approx(0.92)


def test_invalid_input_run_is_persisted_as_failed(
    api_client, db_env, test_engine
):
    user = _register_user(api_client, "e2e_failed_run")

    response = _predict(api_client, user, "not a smiles", "SN2")
    assert response.status_code == 200, response.text
    assert response.json()["success"] is False

    run = _latest_run(test_engine, user["user_id"], "not a smiles")
    assert run.status == "failed"

    with test_engine.connect() as conn:
        steps = conn.execute(
            text(
                "SELECT agent_name, status FROM workflow_steps "
                "WHERE workflow_run_id = :run_id"
            ),
            {"run_id": run.id},
        ).all()

    assert len(steps) == 1
    assert steps[0].agent_name == "validator"
    assert steps[0].status == "failed"


def test_two_users_predict_concurrently(
    api_client, db_env, fake_llm, fake_model, fake_rag, test_engine
):
    first_user = _register_user(api_client, "e2e_concurrent_a")
    second_user = _register_user(api_client, "e2e_concurrent_b")

    def call(user):
        return _predict(
            api_client,
            user,
            "CCO",
            "Oxidation",
            pdf_context=["fake.pdf"],
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(call, [first_user, second_user]))

    assert all(response.status_code == 200 for response in responses)
    assert all(response.json()["success"] is True for response in responses)

    with test_engine.connect() as conn:
        runs = conn.execute(
            text(
                "SELECT id FROM workflow_runs "
                "WHERE user_id IN (:first_user, :second_user)"
            ),
            {
                "first_user": UUID(first_user["user_id"]),
                "second_user": UUID(second_user["user_id"]),
            },
        ).scalars().all()

    assert len(runs) == 2
    assert len(set(runs)) == 2
