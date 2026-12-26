"""DB-backed API tests for predictions retrieval and human feedback.

Exercises the complete prediction -> persistence -> review -> feedback cycle
through the FastAPI application against the real test PostgreSQL database, with
only the external reaction model and LLM calls replaced by deterministic
fakes.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from uuid import UUID, uuid4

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
                "model_reactants": reactants,
                "resolved_reagents": [],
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


def _run_prediction(
    api_client,
    user: dict,
    *,
    reactants: str = "CCO",
    mechanism: str = "Oxidation",
) -> tuple[dict, str]:
    response = api_client.post(
        "/predict",
        headers=user["headers"],
        json={"reactants": reactants, "mechanism": mechanism},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is True, body["warnings"]
    run_id = body["metadata"]["workflow_run_id"]
    assert run_id
    return body, run_id


def _list_predictions(api_client, user: dict, run_id: str) -> list[dict]:
    response = api_client.get(
        f"/predictions/{run_id}", headers=user["headers"]
    )
    assert response.status_code == 200, response.text
    return response.json()


def _register_user(api_client, prefix: str = "feedback") -> dict:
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
        "api_key": payload["api_key"]["api_key"],
        "scopes": payload["api_key"]["scopes"],
        "headers": {"X-API-Key": payload["api_key"]["api_key"]},
    }


def test_full_prediction_and_feedback_cycle(
    api_client, registered_user, fake_externals, test_engine
):
    body, run_id = _run_prediction(api_client, registered_user)
    assert body["prediction"] == "CC=O"
    assert body["metadata"]["verification_status"] == "verified"
    assert body["metadata"]["workflow_run_id"] == run_id

    predictions = _list_predictions(api_client, registered_user, run_id)
    assert len(predictions) >= 2
    assert [p["attempt_no"] for p in predictions] == list(
        range(1, len(predictions) + 1)
    )
    historical = predictions[0]
    final = predictions[-1]
    assert historical["confidence"] == pytest.approx(0.92)
    assert final["prediction"] == "CC=O"
    assert final["confidence"] is None
    assert final["verification_status"] == "verified"
    assert final["model_name"] == "fake-predictor"
    assert final["model_version"] == "test"

    # Single-prediction retrieval returns the same stored summary.
    single = api_client.get(
        f"/predictions/{run_id}/{final['id']}",
        headers=registered_user["headers"],
    )
    assert single.status_code == 200, single.text
    assert single.json() == final

    feedback = api_client.post(
        "/feedback",
        headers=registered_user["headers"],
        json={
            "run_id": run_id,
            "prediction_id": final["id"],
            "decision": "accept",
            "comment": "Correct oxidation product.",
        },
    )
    assert feedback.status_code == 201, feedback.text
    review = feedback.json()
    assert review["decision"] == "approve"
    assert review["mode"] == "post_prediction"
    assert review["workflow_run_id"] == run_id
    assert review["prediction_id"] == final["id"]
    assert review["reviewer_id"] == registered_user["user_id"]
    assert review["comment"] == "Correct oxidation product."
    assert review["edited_fields"] == {}

    snapshot = review["payload_snapshot"]
    assert snapshot["prediction_id"] == final["id"]
    assert snapshot["prediction"] == "CC=O"
    assert snapshot["confidence"] is None
    assert snapshot["verification_status"] == "verified"
    assessment = snapshot["confidence_assessment"]
    assert assessment["not_a_probability"] is True
    assert assessment["calibrated_probability"] is None
    assert assessment["confidence_level"] in {
        "high",
        "medium",
        "low",
        "uncertain",
    }
    mechanism = snapshot["mechanism_inference"]
    assert mechanism["inference_only"] is True
    assert mechanism["not_validation"] is True
    assert mechanism["mechanism"] in {
        "SN1",
        "SN2",
        "Oxidation",
        "unknown",
        "uncertain",
    }

    listed = api_client.get(
        f"/feedback/{run_id}", headers=registered_user["headers"]
    )
    assert listed.status_code == 200, listed.text
    assert [item["id"] for item in listed.json()] == [review["id"]]

    # Feedback is audit-only: it must not mutate stored predictions or trigger
    # retraining / a new prediction attempt.
    assert len(_list_predictions(api_client, registered_user, run_id)) == len(
        predictions
    )
    with test_engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT decision, mode, prediction_id, reviewer_id, payload_snapshot "
                "FROM human_reviews WHERE id = :id"
            ),
            {"id": UUID(review["id"])},
        ).one()
        assert row.decision == "approve"
        assert row.mode == "post_prediction"
        assert row.prediction_id == UUID(final["id"])
        assert row.reviewer_id == UUID(registered_user["user_id"])
        assert row.payload_snapshot["prediction"] == "CC=O"

        audit = conn.execute(
            text(
                "SELECT action, resource_type, resource_id, workflow_run_id "
                "FROM audit_logs WHERE resource_id = :id"
            ),
            {"id": UUID(review["id"])},
        ).one()
        assert audit.action == "feedback_submitted"
        assert audit.resource_type == "human_review"
        assert audit.workflow_run_id == UUID(run_id)


def test_reject_and_correct_decisions_map_to_existing_review_decisions(
    api_client, registered_user, fake_externals
):
    _, run_id = _run_prediction(api_client, registered_user)
    final = _list_predictions(api_client, registered_user, run_id)[-1]

    rejected = api_client.post(
        "/feedback",
        headers=registered_user["headers"],
        json={
            "run_id": run_id,
            "prediction_id": final["id"],
            "decision": "reject",
            "comment": "Wrong oxidation state.",
        },
    )
    assert rejected.status_code == 201, rejected.text
    assert rejected.json()["decision"] == "reject"

    # 'correct' requires the corrected product in edited_fields.
    missing_correction = api_client.post(
        "/feedback",
        headers=registered_user["headers"],
        json={
            "run_id": run_id,
            "prediction_id": final["id"],
            "decision": "correct",
            "comment": "No replacement supplied.",
        },
    )
    assert missing_correction.status_code == 400
    assert "edited_fields" in missing_correction.json()["detail"]

    listed = api_client.get(
        f"/feedback/{run_id}", headers=registered_user["headers"]
    )
    assert listed.status_code == 200
    assert [item["decision"] for item in listed.json()] == ["reject"]

    corrected = api_client.post(
        "/feedback",
        headers=registered_user["headers"],
        json={
            "run_id": run_id,
            "prediction_id": final["id"],
            "decision": "correct",
            "comment": "Over-oxidized product corrected.",
            "edited_fields": {
                "prediction": "CC(=O)O",
                "note": "carboxylic acid expected",
            },
        },
    )
    assert corrected.status_code == 201, corrected.text
    corrected_body = corrected.json()
    assert corrected_body["decision"] == "modify"
    assert corrected_body["edited_fields"] == {
        "prediction": "CC(=O)O",
        "note": "carboxylic acid expected",
    }
    # The audit snapshot keeps the original stored prediction.
    assert corrected_body["payload_snapshot"]["prediction"] == "CC=O"

    listed_after = api_client.get(
        f"/feedback/{run_id}", headers=registered_user["headers"]
    )
    assert listed_after.status_code == 200
    assert [item["decision"] for item in listed_after.json()] == [
        "reject",
        "modify",
    ]

    # Correcting via feedback must not overwrite the stored prediction.
    stored = api_client.get(
        f"/predictions/{run_id}", headers=registered_user["headers"]
    )
    assert stored.status_code == 200
    assert stored.json()[-1]["prediction"] == "CC=O"


def test_feedback_and_prediction_endpoint_validation_and_ownership(
    api_client, registered_user, fake_externals
):
    _, run_id = _run_prediction(api_client, registered_user)
    _, other_run_id = _run_prediction(
        api_client, registered_user, reactants="CCBr", mechanism="SN2"
    )
    first_final = _list_predictions(api_client, registered_user, run_id)[-1]
    other_final = _list_predictions(
        api_client, registered_user, other_run_id
    )[-1]

    # Malformed IDs -> 400.
    bad_run = api_client.post(
        "/feedback",
        headers=registered_user["headers"],
        json={"run_id": "not-a-uuid", "decision": "accept"},
    )
    assert bad_run.status_code == 400
    assert bad_run.json()["detail"] == "Invalid run ID."

    bad_prediction = api_client.post(
        "/feedback",
        headers=registered_user["headers"],
        json={
            "run_id": run_id,
            "prediction_id": "not-a-uuid",
            "decision": "accept",
        },
    )
    assert bad_prediction.status_code == 400
    assert bad_prediction.json()["detail"] == "Invalid prediction ID."

    # Unknown run / prediction -> 404.
    missing_run = api_client.post(
        "/feedback",
        headers=registered_user["headers"],
        json={"run_id": str(uuid4()), "decision": "accept"},
    )
    assert missing_run.status_code == 404
    assert missing_run.json()["detail"] == "Workflow run not found."

    missing_prediction = api_client.post(
        "/feedback",
        headers=registered_user["headers"],
        json={
            "run_id": run_id,
            "prediction_id": str(uuid4()),
            "decision": "accept",
        },
    )
    assert missing_prediction.status_code == 404
    assert missing_prediction.json()["detail"] == "Prediction not found."

    # Prediction must belong to the referenced run.
    cross_run_prediction = api_client.post(
        "/feedback",
        headers=registered_user["headers"],
        json={
            "run_id": run_id,
            "prediction_id": other_final["id"],
            "decision": "accept",
        },
    )
    assert cross_run_prediction.status_code == 403
    assert (
        cross_run_prediction.json()["detail"]
        == "Prediction does not belong to this workflow run."
    )

    # Another authenticated user cannot read or review this run.
    other_user = _register_user(api_client, "other")
    foreign_feedback = api_client.post(
        "/feedback",
        headers=other_user["headers"],
        json={"run_id": run_id, "decision": "accept"},
    )
    assert foreign_feedback.status_code == 403
    assert (
        foreign_feedback.json()["detail"]
        == "Workflow run does not belong to the authenticated user."
    )

    foreign_list_feedback = api_client.get(
        f"/feedback/{run_id}", headers=other_user["headers"]
    )
    assert foreign_list_feedback.status_code == 403

    foreign_list_predictions = api_client.get(
        f"/predictions/{run_id}", headers=other_user["headers"]
    )
    assert foreign_list_predictions.status_code == 403

    foreign_get_prediction = api_client.get(
        f"/predictions/{run_id}/{first_final['id']}",
        headers=other_user["headers"],
    )
    assert foreign_get_prediction.status_code == 403

    # Invalid / unknown IDs on GET endpoints.
    assert (
        api_client.get(
            "/feedback/not-a-uuid", headers=registered_user["headers"]
        ).status_code
        == 400
    )
    assert (
        api_client.get(
            f"/feedback/{uuid4()}", headers=registered_user["headers"]
        ).status_code
        == 404
    )
    assert (
        api_client.get(
            "/predictions/not-a-uuid", headers=registered_user["headers"]
        ).status_code
        == 400
    )
    assert (
        api_client.get(
            f"/predictions/{uuid4()}", headers=registered_user["headers"]
        ).status_code
        == 404
    )
    assert (
        api_client.get(
            f"/predictions/{run_id}/not-a-uuid",
            headers=registered_user["headers"],
        ).status_code
        == 400
    )
    assert (
        api_client.get(
            f"/predictions/{run_id}/{uuid4()}",
            headers=registered_user["headers"],
        ).status_code
        == 404
    )
    wrong_run_prediction = api_client.get(
        f"/predictions/{run_id}/{other_final['id']}",
        headers=registered_user["headers"],
    )
    assert wrong_run_prediction.status_code == 403

    # Unsupported decision is rejected with 400.
    bad_decision = api_client.post(
        "/feedback",
        headers=registered_user["headers"],
        json={"run_id": run_id, "decision": "approve"},
    )
    assert bad_decision.status_code == 400
    assert "Invalid decision" in bad_decision.json()["detail"]


def test_feedback_and_prediction_endpoints_enforce_scopes(
    api_client, registered_user, fake_externals
):
    _, run_id = _run_prediction(api_client, registered_user)
    final = _list_predictions(api_client, registered_user, run_id)[-1]

    created = api_client.post(
        "/auth/api-keys",
        headers=registered_user["headers"],
        json={"name": "predict-only", "scopes": ["predict"]},
    )
    assert created.status_code == 200, created.text
    predict_only_headers = {"X-API-Key": created.json()["api_key"]}

    write_denied = api_client.post(
        "/feedback",
        headers=predict_only_headers,
        json={"run_id": run_id, "decision": "accept"},
    )
    assert write_denied.status_code == 403
    assert "reviews:write" in write_denied.json()["detail"]

    read_denied = api_client.get(
        f"/predictions/{run_id}", headers=predict_only_headers
    )
    assert read_denied.status_code == 403
    assert "reviews:read" in read_denied.json()["detail"]

    read_denied_feedback = api_client.get(
        f"/feedback/{run_id}", headers=predict_only_headers
    )
    assert read_denied_feedback.status_code == 403
    assert "reviews:read" in read_denied_feedback.json()["detail"]

    # A key with only reviews:read can read but not write feedback.
    read_key_created = api_client.post(
        "/auth/api-keys",
        headers=registered_user["headers"],
        json={"name": "reviews-read", "scopes": ["reviews:read"]},
    )
    assert read_key_created.status_code == 200
    read_headers = {"X-API-Key": read_key_created.json()["api_key"]}
    assert (
        api_client.get(
            f"/predictions/{run_id}", headers=read_headers
        ).status_code
        == 200
    )
    denied = api_client.post(
        "/feedback",
        headers=read_headers,
        json={"run_id": run_id, "prediction_id": final["id"], "decision": "accept"},
    )
    assert denied.status_code == 403
    assert "reviews:write" in denied.json()["detail"]


def test_legacy_prediction_rows_remain_readable_and_reviewable(
    api_client, registered_user, fake_externals, test_engine
):
    user_id = UUID(registered_user["user_id"])
    legacy_run_id = uuid4()
    legacy_prediction_id = uuid4()

    with test_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO workflow_runs "
                "(id, user_id, task_type, status, smiles, conditions, "
                "state_snapshot, started_at, created_at, updated_at) "
                "VALUES (:id, :user_id, 'prediction', 'completed', 'CCO', "
                "CAST(:conditions AS jsonb), CAST(:snapshot AS jsonb), "
                "now(), now(), now())"
            ),
            {
                "id": legacy_run_id,
                "user_id": user_id,
                "conditions": json.dumps({"oxidant": "PCC"}),
                "snapshot": json.dumps({}),
            },
        )
        conn.execute(
            text(
                "INSERT INTO predictions "
                "(id, workflow_run_id, attempt_no, prediction, confidence, "
                "prediction_mechanism, prediction_metadata, validation_results, "
                "warnings, model_name, model_version, created_at) "
                "VALUES (:id, :run_id, 1, 'CC=O', 0.75, 'Oxidation', "
                "CAST(:metadata AS jsonb), CAST(:validation AS jsonb), "
                "CAST(:warnings AS jsonb), 'legacy-model', 'v0', now())"
            ),
            {
                "id": legacy_prediction_id,
                "run_id": legacy_run_id,
                "metadata": json.dumps(
                    {
                        "model": "legacy-model",
                        "version": "v0",
                        "candidates": [],
                    }
                ),
                "validation": json.dumps({"product_validation": True}),
                "warnings": json.dumps([]),
            },
        )

    listed = api_client.get(
        f"/predictions/{legacy_run_id}",
        headers=registered_user["headers"],
    )
    assert listed.status_code == 200, listed.text
    items = listed.json()
    assert len(items) == 1
    assert items[0]["id"] == str(legacy_prediction_id)
    assert items[0]["prediction"] == "CC=O"
    assert items[0]["confidence"] == pytest.approx(0.75)
    assert items[0]["verification_status"] is None
    assert items[0]["model_name"] == "legacy-model"

    # Feedback can be attached to a legacy run; the snapshot reflects the
    # legacy row honestly without inventing missing Final Prototype metadata.
    feedback = api_client.post(
        "/feedback",
        headers=registered_user["headers"],
        json={
            "run_id": str(legacy_run_id),
            "prediction_id": str(legacy_prediction_id),
            "decision": "accept",
        },
    )
    assert feedback.status_code == 201, feedback.text
    review = feedback.json()
    assert review["decision"] == "approve"
    assert review["payload_snapshot"]["prediction"] == "CC=O"
    assert review["payload_snapshot"]["verification_status"] is None
    assert review["payload_snapshot"]["confidence_assessment"] is None
    assert review["payload_snapshot"]["mechanism_inference"] is None
