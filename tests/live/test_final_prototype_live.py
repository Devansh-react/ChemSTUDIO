"""Opt-in live full-workflow verification against a running ReactionT5v2 service.

Runs the complete Final Prototype workflow through the real FastAPI endpoint
and the real ReactionT5v2 HTTP model service, then verifies API response,
database persistence, and the prediction -> feedback cycle.

The external verification/explainer LLM calls are replaced with deterministic
stubs so the test is repeatable; the reaction prediction itself is NOT mocked
and goes over HTTP to ``REACTION_T5V2_ENDPOINT``.

Run locally against a real service:

    REACTION_T5V2_LIVE_TEST=1 \
    REACTION_T5V2_ENDPOINT=http://127.0.0.1:8001 \
    python -m pytest -q tests/live/test_final_prototype_live.py
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest
from sqlalchemy import text

import api.routes as routes
from database.database import Database
from tools.chemistry.RDKit_tool import validate_smiles

LIVE_TEST_FLAG = os.getenv("REACTION_T5V2_LIVE_TEST", "").strip().lower()
LIVE_ENDPOINT = os.getenv("REACTION_T5V2_ENDPOINT", "").strip().rstrip("/")
LIVE_ENABLED = LIVE_TEST_FLAG in {"1", "true", "yes", "on"}

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        not LIVE_ENABLED,
        reason=(
            "Opt-in live full-workflow tests require "
            "REACTION_T5V2_LIVE_TEST=1."
        ),
    ),
    pytest.mark.skipif(
        not LIVE_ENDPOINT,
        reason=(
            "Opt-in live full-workflow tests require REACTION_T5V2_ENDPOINT."
        ),
    ),
]

ROOT = Path(__file__).resolve().parents[2]
GOLDEN_PATH = ROOT / "tests" / "golden_dataset" / "reactions.json"


def _canonical(smiles: str) -> str:
    result = validate_smiles(smiles)
    assert result.get("is_valid") is True, result
    return result["canonical_smiles"]


def _golden_record(reaction_id: str) -> dict:
    records = json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))
    for record in records:
        if record.get("reaction_id") == reaction_id:
            return record
    raise AssertionError(f"Missing golden record {reaction_id}")


def _request_from_record(record: dict) -> dict:
    reactants = ".".join(
        str(smi).strip()
        for smi in (
            record.get("canonical_reactant_smiles")
            or record.get("reactant_smiles")
            or []
        )
        if str(smi).strip()
    )
    conditions = dict(record.get("conditions") or {})
    for key in ("reagents", "catalysts", "solvents"):
        value = record.get(key)
        if isinstance(value, list) and value:
            conditions[key] = list(value)
    return {
        "reactants": reactants,
        "conditions": conditions,
        "mechanism": record.get("mechanism"),
    }


@pytest.fixture
def review_headers(api_client, registered_user):
    """Create a key with the review scopes needed for history/feedback routes."""
    created = api_client.post(
        "/auth/api-keys",
        headers=registered_user["headers"],
        json={
            "name": "Live workflow review key",
            "scopes": ["predict", "reviews:read", "reviews:write"],
        },
    )
    assert created.status_code == 200, created.text
    return {"X-API-Key": created.json()["api_key"]}


@pytest.fixture
def live_api_env(monkeypatch: pytest.MonkeyPatch, test_database_url: str):
    # Point route-internal Database() at the test DB.
    monkeypatch.setattr(routes, "Database", lambda: Database(test_database_url))
    monkeypatch.setenv("REACTION_T5V2_ENDPOINT", LIVE_ENDPOINT)
    monkeypatch.setenv("ENABLE_LLM_PREDICTION_FALLBACK", "0")
    # Stub only the external LLM verification/explanation calls. The reaction
    # predictor contains the real ReactionT5v2 adapter path and is untouched.
    monkeypatch.setattr(
        "tools.verification.Context_verifier.call_llm",
        lambda prompt: SimpleNamespace(content="0.9"),
    )
    monkeypatch.setattr(
        "tools.verification.mechaism_verifier.call_llm",
        lambda prompt: SimpleNamespace(content="0.9"),
    )
    monkeypatch.setattr(
        "agents.explainer.call_llm",
        lambda prompt: SimpleNamespace(content="Mock explanation report."),
    )


def _fetch_db_state(test_engine, run_id: str, user_id: str):
    with test_engine.connect() as conn:
        run = conn.execute(
            text(
                "SELECT id, user_id, status, task_type FROM workflow_runs "
                "WHERE id = :id"
            ),
            {"id": UUID(run_id)},
        ).one()
        steps = conn.execute(
            text(
                "SELECT agent_name, status FROM workflow_steps "
                "WHERE workflow_run_id = :run_id ORDER BY step_number"
            ),
            {"run_id": UUID(run_id)},
        ).all()
        predictions = conn.execute(
            text(
                "SELECT id, attempt_no, prediction, confidence, "
                "prediction_mechanism, prediction_metadata, validation_results, "
                "warnings, model_name, model_version "
                "FROM predictions WHERE workflow_run_id = :run_id "
                "ORDER BY attempt_no"
            ),
            {"run_id": UUID(run_id)},
        ).all()
    return run, steps, predictions


def test_live_verified_workflow_api_db_feedback(
    api_client,
    registered_user,
    review_headers,
    live_api_env,
    test_engine,
):
    record = _golden_record("RXN_006")
    expected = record["canonical_product_smiles"]

    started = time.perf_counter()
    response = api_client.post(
        "/predict",
        headers=review_headers,
        json=_request_from_record(record),
    )
    elapsed_ms = round((time.perf_counter() - started) * 1000, 1)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is True, body["warnings"]
    assert body["prediction"]
    assert _canonical(body["prediction"]) == expected
    assert body["explanation"] == "Mock explanation report."
    assert body["verification"]["status"] == "verified"

    metadata = body["metadata"]
    run_id = metadata["workflow_run_id"]
    assert run_id
    assert metadata["verification_status"] == "verified"
    assert metadata["verification_metadata"]["status"] == "verified"
    assert metadata["original_prediction"]
    assert metadata["selected_candidate"]
    assert metadata["selected_candidate"]["smiles"]
    assert metadata["selection_metadata"]["selection_mode"] == "product_ranking"
    assert metadata["selection_metadata"]["fallback_used"] is False
    assert metadata["product_ranking"]["candidates"]
    assert metadata["product_ranking"]["ranking_method"]
    assert metadata["product_ranking_version"] is not None

    mechanism = metadata["mechanism_inference"]
    assert mechanism["mechanism"] in {
        "SN1",
        "SN2",
        "Oxidation",
        "unknown",
        "uncertain",
    }
    assert mechanism["inference_only"] is True
    assert mechanism["not_validation"] is True
    assert isinstance(mechanism["evidence"], list)
    assert isinstance(mechanism["reasoning"], str) and mechanism["reasoning"]
    assert isinstance(mechanism["factors"], dict)

    confidence = metadata["confidence_assessment"]
    assert confidence["confidence_level"] in {
        "high",
        "medium",
        "low",
        "uncertain",
    }
    assert confidence["not_a_probability"] is True
    assert confidence["calibrated_probability"] is None
    assert set(confidence["signal_scores"]) == {
        "verification",
        "product_ranker",
        "model_beam",
        "structural_validity",
    }
    assert confidence["signal_scores"]["verification"] == 100.0
    assert sum(confidence["weights"].values()) == 100
    assert isinstance(confidence["uncertainty_indicators"], list)
    # An uncalibrated model score must not be reported as the final confidence.
    assert not isinstance(body["confidence"], str)

    run, steps, predictions = _fetch_db_state(
        test_engine, run_id, registered_user["user_id"]
    )
    assert run.user_id == UUID(registered_user["user_id"])
    assert run.status == "completed"
    assert run.task_type == "prediction"

    step_agents = [row.agent_name for row in steps]
    for expected_agent in (
        "validator",
        "retriever",
        "pre_review",
        "predictor",
        "product_ranker",
        "verifier",
        "mechanism_inference",
        "confidence_assessment",
        "explainer",
    ):
        assert expected_agent in step_agents, step_agents

    assert len(predictions) >= 2
    assert [row.attempt_no for row in predictions] == list(
        range(1, len(predictions) + 1)
    )
    historical = predictions[0]
    final = predictions[-1]
    assert historical.prediction
    assert "finalized" not in (historical.prediction_metadata or {})
    assert final.prediction == body["prediction"]
    # No calibrated probability is stored in the numeric confidence column.
    assert final.confidence is None
    assert final.prediction_mechanism == mechanism["mechanism"]
    assert final.model_name == metadata.get("model")
    assert final.model_version == metadata.get("version")
    final_meta = final.prediction_metadata
    assert final_meta["finalized"] is True
    assert final_meta["verification_status"] == "verified"
    assert final_meta["mechanism_inference"]["not_validation"] is True
    assert final_meta["confidence_assessment"]["not_a_probability"] is True
    assert final_meta["confidence_assessment"]["calibrated_probability"] is None
    assert final_meta["product_ranking"]["candidates"]
    assert final_meta["selected_candidate"]["smiles"]
    assert final_meta["selection_metadata"]["selection_mode"] == "product_ranking"
    assert final_meta["verification_metadata"]["status"] == "verified"
    assert final.validation_results["product_validation"] is True

    listed = api_client.get(
        f"/predictions/{run_id}", headers=review_headers
    )
    assert listed.status_code == 200, listed.text
    listed_body = listed.json()
    assert [item["attempt_no"] for item in listed_body] == [
        row.attempt_no for row in predictions
    ]
    assert listed_body[-1]["prediction"] == body["prediction"]
    assert listed_body[-1]["verification_status"] == "verified"
    assert listed_body[-1]["confidence"] is None
    assert listed_body[-1]["model_name"] == metadata.get("model")

    single = api_client.get(
        f"/predictions/{run_id}/{final.id}",
        headers=review_headers,
    )
    assert single.status_code == 200, single.text
    detail = single.json()
    # The detail endpoint extends the summary contract with audit metadata.
    for key in (
        "id",
        "workflow_run_id",
        "attempt_no",
        "prediction",
        "confidence",
        "prediction_mechanism",
        "verification_status",
        "model_name",
        "model_version",
        "created_at",
    ):
        assert detail[key] == listed_body[-1][key]
    assert detail["prediction_metadata"]["finalized"] is True

    feedback = api_client.post(
        "/feedback",
        headers=review_headers,
        json={
            "run_id": run_id,
            "prediction_id": str(final.id),
            "decision": "accept",
            "comment": f"Live verified product accepted (latency {elapsed_ms} ms).",
        },
    )
    assert feedback.status_code == 201, feedback.text
    review = feedback.json()
    assert review["decision"] == "approve"
    assert review["mode"] == "post_prediction"
    assert review["prediction_id"] == str(final.id)
    assert review["payload_snapshot"]["prediction"] == body["prediction"]
    assert review["payload_snapshot"]["verification_status"] == "verified"
    assert (
        review["payload_snapshot"]["confidence_assessment"]["not_a_probability"]
        is True
    )
    assert review["payload_snapshot"]["mechanism_inference"]["inference_only"] is True

    listed_feedback = api_client.get(
        f"/feedback/{run_id}", headers=review_headers
    )
    assert listed_feedback.status_code == 200
    assert [item["id"] for item in listed_feedback.json()] == [review["id"]]

    # Feedback must not mutate stored predictions or trigger retraining.
    assert len(_fetch_db_state(test_engine, run_id, registered_user["user_id"])[2]) == len(
        predictions
    )


def test_live_unverified_ranked_fallback_is_persisted_honestly(
    api_client,
    registered_user,
    review_headers,
    live_api_env,
    test_engine,
    monkeypatch,
):
    # Force the verifier to reject every ranked candidate after the real live
    # model + validator + ProductRanker have run. This exercises the live
    # unverified fallback path without changing model/ranking logic.
    import agents.verifier as verifier_module

    def reject_candidate(ranked, metadata, position):
        return False, "forced live-test verification failure", None

    monkeypatch.setattr(
        verifier_module, "_verify_ranked_candidate", reject_candidate
    )

    record = _golden_record("RXN_006")
    response = api_client.post(
        "/predict",
        headers=review_headers,
        json=_request_from_record(record),
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is False
    assert body["prediction"]
    assert body["verification"]["status"] == "unverified"

    metadata = body["metadata"]
    run_id = metadata["workflow_run_id"]
    assert metadata["verification_status"] == "unverified"
    assert metadata["verification_metadata"]["status"] == "unverified"
    assert metadata["verification_metadata"]["fallback_used"] is True
    assert metadata["selection_metadata"]["fallback_used"] is True
    assert metadata["selection_metadata"]["selection_mode"] == "ranked_fallback"
    assert metadata["selected_candidate"] is None
    assert "no ranked candidate passed verification" in (
        metadata["verification_metadata"]["fallback_reason"] or ""
    )
    confidence = metadata["confidence_assessment"]
    assert confidence["confidence_level"] in {"low", "uncertain"}
    assert "prediction_not_verified" in confidence["uncertainty_indicators"]
    assert confidence["calibrated_probability"] is None
    assert metadata["mechanism_inference"]["inference_only"] is True

    _, _, predictions = _fetch_db_state(
        test_engine, run_id, registered_user["user_id"]
    )
    assert len(predictions) >= 2
    final = predictions[-1]
    assert final.prediction == body["prediction"]
    assert final.confidence is None
    assert final.prediction_metadata["finalized"] is True
    assert final.prediction_metadata["verification_status"] == "unverified"
    assert final.prediction_metadata["selection_metadata"]["fallback_used"] is True
    assert final.validation_results["product_validation"] is False

    listed = api_client.get(
        f"/predictions/{run_id}", headers=review_headers
    )
    assert listed.status_code == 200
    assert listed.json()[-1]["verification_status"] == "unverified"
    assert listed.json()[-1]["confidence"] is None

    # User can reject an unverified fallback prediction; feedback is stored.
    feedback = api_client.post(
        "/feedback",
        headers=review_headers,
        json={
            "run_id": run_id,
            "prediction_id": str(final.id),
            "decision": "reject",
            "comment": "Unverified fallback rejected.",
        },
    )
    assert feedback.status_code == 201, feedback.text
    assert feedback.json()["decision"] == "reject"
    assert feedback.json()["payload_snapshot"]["verification_status"] == "unverified"


def test_live_model_unavailable_and_invalid_smiles_error_paths(
    api_client,
    registered_user,
    live_api_env,
    test_engine,
    monkeypatch,
):
    # 1) Real model service unreachable (connection refused).
    monkeypatch.setenv("REACTION_T5V2_ENDPOINT", "http://127.0.0.1:9")
    started = time.perf_counter()
    response = api_client.post(
        "/predict",
        headers=registered_user["headers"],
        json={"reactants": "CCO", "mechanism": "Oxidation"},
    )
    elapsed_ms = round((time.perf_counter() - started) * 1000, 1)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is False
    assert body["prediction"] is None
    assert any(
        "Prediction service unavailable." in warning
        for warning in body["warnings"]
    )
    assert set(body) >= {
        "success",
        "prediction",
        "confidence",
        "mechanism",
        "explanation",
        "verification",
        "metadata",
        "warnings",
    }

    failed_run_id = UUID(body["metadata"]["workflow_run_id"])
    with test_engine.connect() as conn:
        run = conn.execute(
            text("SELECT status FROM workflow_runs WHERE id = :id"),
            {"id": failed_run_id},
        ).one()
        assert run.status in {"failed", "completed", "running"}
        prediction_count = conn.execute(
            text(
                "SELECT count(*) FROM predictions WHERE workflow_run_id = :id"
            ),
            {"id": failed_run_id},
        ).scalar_one()
    assert prediction_count == 0

    # 2) Invalid SMILES is rejected before any model call.
    invalid = api_client.post(
        "/predict",
        headers=registered_user["headers"],
        json={"reactants": "not a smiles", "mechanism": "SN2"},
    )
    assert invalid.status_code == 200, invalid.text
    invalid_body = invalid.json()
    assert invalid_body["success"] is False
    assert invalid_body["prediction"] is None
    assert any(
        "Invalid SMILES" in warning
        for warning in invalid_body["warnings"]
    )
    assert elapsed_ms < 60000
