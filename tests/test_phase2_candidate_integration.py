"""Phase 2 end-to-end candidate validation through the ChemStudio API.

Exercises a real HTTP ReactionT5v2 request contract against a local stub
server, the real ReactionPredictor/adapter, candidate validation and
deduplication, selection, the supervisor workflow, verifier, and persistence.
The stub HTTP server is NOT the actual ReactionT5v2 model and these tests do
not represent live model accuracy evaluation.
"""

from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any, Callable
from uuid import UUID

import pytest
from sqlalchemy import text

import api.routes as routes
from database.database import Database


class _StubLLMResponse:
    content = "0.9"


def _mock_auxiliary_llms(
    monkeypatch: pytest.MonkeyPatch, test_database_url: str
) -> None:
    monkeypatch.setattr(
        routes, "Database", lambda: Database(test_database_url)
    )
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
    # No literature context is attached in these API fixtures; stub the
    # context/mechanism verifier scores so the workflow exercises one
    # prediction pass instead of unrelated retriever retries.
    monkeypatch.setattr(
        "agents.verifier.verify_prediction_with_context",
        lambda *args, **kwargs: 1.0,
    )
    monkeypatch.setattr(
        "agents.verifier.validate_mechanism",
        lambda *args, **kwargs: 1.0,
    )


@contextmanager
def _t5v2_server(
    predict_handler: Callable[[dict[str, Any]], tuple[int, Any]],
):
    calls: dict[str, Any] = {"predict": [], "health": 0}

    class Handler(BaseHTTPRequestHandler):
        def _write(self, status_code: int, payload: Any) -> None:
            data = json.dumps(payload).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/health":
                calls["health"] += 1
                self._write(200, {"status": "ok"})
                return
            self._write(404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            if self.path != "/predict/forward":
                self._write(404, {"error": "not found"})
                return
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length) or b"{}")
            calls["predict"].append(payload)
            status_code, body = predict_handler(payload)
            self._write(status_code, body)

        def log_message(self, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", calls
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _t5v2_response() -> dict[str, Any]:
    return {
        "task": "forward",
        "input": "CCBr",
        "model": "ReactionT5v2-stub",
        "predictions": [
            {"rank": 1, "smiles": "CCBr", "score": -0.10},
            {"rank": 2, "smiles": "not a smiles", "score": -0.20},
            {"rank": 3, "smiles": "CC=O", "score": -0.30},
            {"rank": 4, "smiles": "O=CC", "score": -0.40},
            {"rank": 5, "smiles": "CCC=O", "score": -0.50},
        ],
    }


def test_end_to_end_rejected_candidates_retained_and_valid_selected(
    api_client,
    registered_user,
    test_database_url,
    test_engine,
    monkeypatch,
):
    _mock_auxiliary_llms(monkeypatch, test_database_url)
    monkeypatch.delenv("MODEL_ENDPOINT", raising=False)

    with _t5v2_server(lambda payload: (200, _t5v2_response())) as (
        model_url,
        calls,
    ):
        monkeypatch.setenv("REACTION_T5V2_ENDPOINT", model_url)
        response = api_client.post(
            "/predict",
            headers=registered_user["headers"],
            json={
                "reactants": "CCBr",
                "mechanism": "SN2",
                "conditions": {"solvent": "DMF"},
            },
        )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is True, body["warnings"]
    assert body["prediction"] == "CC=O"
    assert body["verification"]["results"]["product_validation"] is True

    assert len(calls["predict"]) == 1
    payload = calls["predict"][0]
    assert set(payload) == {
        "reactant",
        "reagent",
        "num_beams",
        "num_return_sequences",
    }
    assert payload["reactant"] == "CCBr"
    assert payload["reagent"] == "solvent: DMF"

    metadata = body["metadata"]
    rows = metadata["candidates"]
    assert len(rows) == 5
    assert [row["model_rank"] for row in rows] == [1, 2, 3, 4, 5]

    rejected_reactant = rows[0]
    assert rejected_reactant["smiles"] == "CCBr"
    assert rejected_reactant["model_score"] == -0.10
    assert rejected_reactant["chemical_valid"] is False
    assert rejected_reactant["rejected"] is True
    assert "no_reaction" in rejected_reactant["rejection_reason"]

    rejected_invalid = rows[1]
    assert rejected_invalid["chemical_valid"] is False
    assert rejected_invalid["rejected"] is True
    assert rejected_invalid["rejection_reason"]

    selected = rows[2]
    assert selected["chemical_valid"] is True
    assert selected["canonical_smiles"] == "CC=O"

    duplicate = rows[3]
    assert duplicate["is_duplicate"] is True
    assert duplicate["duplicate_of_rank"] == 3
    assert duplicate["canonical_smiles"] == "CC=O"

    assert rows[4]["chemical_valid"] is True

    candidate_validation = metadata["candidate_validation"]
    assert candidate_validation["no_valid_candidate"] is False
    assert candidate_validation["selected_model_rank"] == 3
    assert candidate_validation["selected_smiles"] == "CC=O"
    assert candidate_validation["selected_canonical_smiles"] == "CC=O"
    assert candidate_validation["invalid_candidate_ranks"] == [1, 2]
    assert candidate_validation["duplicate_candidate_ranks"] == [4]
    assert candidate_validation["duplicate_groups"] == {"CC=O": [4]}

    # Persisted audit metadata retains rejected candidates too.
    with test_engine.connect() as connection:
        persisted = connection.execute(
            text(
                "SELECT p.prediction_metadata, p.prediction "
                "FROM predictions p "
                "JOIN workflow_runs r ON r.id = p.workflow_run_id "
                "WHERE r.user_id = :uid AND r.smiles = :smiles "
                "ORDER BY p.created_at DESC LIMIT 1"
            ),
            {
                "uid": UUID(registered_user["user_id"]),
                "smiles": "CCBr",
            },
        ).one()
    assert persisted.prediction == "CC=O"
    persisted_metadata = persisted.prediction_metadata
    assert len(persisted_metadata["candidates"]) == 5
    assert persisted_metadata["candidates"][0]["rejected"] is True
    assert persisted_metadata["candidates"][1]["rejected"] is True


def _rxn_006_ranker_response() -> dict[str, Any]:
    return {
        "task": "forward",
        "input": (
            "Cn1c(=O)c2[nH]c(Br)nc2n(C)c1=O."
            "O=C(CCl)Nc1ccccc1"
        ),
        "model": "ReactionT5v2-stub",
        "predictions": [
            {
                "rank": 1,
                "smiles": "Cn1c(=O)c2c(nc(Br)n2CC(=O)Nc2cccc3ccccc23)n(C)c1=O",
                "score": -0.0187,
            },
            {
                "rank": 2,
                "smiles": "Cn1c(=O)c2c(nc(Br)n2CC(=O)Nc2ccccn2)n(C)c1=O",
                "score": -0.0338,
            },
            {
                "rank": 3,
                "smiles": "Cn1c(=O)c2c(nc(Br)n2CC(=O)Nc2cccc(Br)c2)n(C)c1=O",
                "score": -0.0383,
            },
            {
                "rank": 4,
                "smiles": "Cn1c(=O)c2c(nc(Br)n2CC(=O)Nc2ccccc2)n(C)c1=O",
                "score": -0.0683,
            },
            {
                "rank": 5,
                "smiles": "Cn1c(=O)c2c(nc(Br)n2CC(=O)Nc2ccccc2)n(C)c1=O",
                "score": -0.0900,
            },
        ],
    }


def test_end_to_end_ranker_selected_candidate_becomes_api_prediction(
    api_client,
    registered_user,
    test_database_url,
    monkeypatch,
):
    _mock_auxiliary_llms(monkeypatch, test_database_url)
    monkeypatch.delenv("MODEL_ENDPOINT", raising=False)

    reactants = (
        "Cn1c(=O)c2[nH]c(Br)nc2n(C)c1=O."
        "O=C(CCl)Nc1ccccc1"
    )
    expected = "Cn1c(=O)c2c(nc(Br)n2CC(=O)Nc2ccccc2)n(C)c1=O"
    model_selection = (
        "Cn1c(=O)c2c(nc(Br)n2CC(=O)Nc2cccc3ccccc23)n(C)c1=O"
    )

    with _t5v2_server(
        lambda payload: (200, _rxn_006_ranker_response())
    ) as (model_url, calls):
        monkeypatch.setenv("REACTION_T5V2_ENDPOINT", model_url)
        response = api_client.post(
            "/predict",
            headers=registered_user["headers"],
            json={
                "reactants": reactants,
                "mechanism": (
                    "SN2 nucleophilic substitution at the chloromethyl "
                    "carbon; 8-bromotheophylline N7 attacks the alkyl "
                    "chloride."
                ),
                "conditions": {
                    "base": "K2CO3",
                    "temperature": "room temperature",
                    "time": "74 h",
                    "solvents": ["DMF"],
                },
            },
        )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is True, body["warnings"]
    assert body["prediction"] == expected
    assert body["prediction"] != model_selection
    assert body["verification"]["status"] == "verified"
    assert body["verification"]["results"]["product_validation"] is True
    assert body["verification"]["results"]["retrieved_context_validation"] is True
    assert body["verification"]["results"]["mechanism_validation"] is True

    metadata = body["metadata"]
    # Legacy Phase 2 metadata and original selection are preserved.
    assert metadata["selected_model_rank"] == 1
    assert metadata["selected_smiles"] == model_selection
    assert len(metadata["candidates"]) == 5
    assert metadata["original_prediction"] == model_selection
    # Ranker selection, ordering, and verifier trace are additive metadata.
    assert metadata["selected_candidate"]["model_rank"] == 4
    assert metadata["selected_candidate"]["rank_position"] == 1
    assert metadata["selected_candidate"]["smiles"] == expected
    assert metadata["selection_metadata"]["selection_mode"] == "product_ranking"
    assert metadata["selection_metadata"]["selected_rank_position"] == 1
    assert metadata["selection_metadata"]["selected_model_rank"] == 4
    assert metadata["selection_metadata"]["fallback_used"] is False
    assert metadata["verification_status"] == "verified"
    assert metadata["verification_metadata"]["mode"] == "product_ranking"
    assert metadata["product_ranking_version"] == "1.0.0"
    assert metadata["product_ranking_method"] == "deterministic_factor_scoring_v1"
    assert [
        c["model_rank"] for c in metadata["product_ranking"]["candidates"]
    ] == [4, 1, 2, 3]
    assert metadata["product_ranking"]["total_eligible"] == 4
    assert metadata["product_ranking"]["total_excluded"] == 1
    assert len(calls["predict"]) == 1


def test_end_to_end_all_invalid_candidates_fail_with_audit_metadata(
    api_client,
    registered_user,
    test_database_url,
    test_engine,
    monkeypatch,
):
    _mock_auxiliary_llms(monkeypatch, test_database_url)
    monkeypatch.delenv("MODEL_ENDPOINT", raising=False)

    payload = {
        "task": "forward",
        "model": "ReactionT5v2-stub",
        "predictions": [
            {"rank": 1, "smiles": "CCBr", "score": -0.10},
            {"rank": 2, "smiles": "not a smiles", "score": -0.20},
        ],
    }
    with _t5v2_server(lambda request: (200, payload)) as (model_url, _):
        monkeypatch.setenv("REACTION_T5V2_ENDPOINT", model_url)
        response = api_client.post(
            "/predict",
            headers=registered_user["headers"],
            json={"reactants": "CCBr", "mechanism": "SN2"},
        )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is False
    assert body["prediction"] is None
    assert any(
        "Prediction service unavailable" in warning
        for warning in body["warnings"]
    )

    metadata = body["metadata"]
    assert metadata["selected_model_rank"] is None
    assert metadata["selected_smiles"] is None
    assert metadata["candidate_validation"]["no_valid_candidate"] is True
    assert len(metadata["candidates"]) == 2
    assert all(row["rejected"] for row in metadata["candidates"])

    with test_engine.connect() as connection:
        prediction_count = connection.execute(
            text(
                "SELECT count(*) FROM predictions p "
                "JOIN workflow_runs r ON r.id = p.workflow_run_id "
                "WHERE r.user_id = :uid AND r.smiles = :smiles"
            ),
            {
                "uid": UUID(registered_user["user_id"]),
                "smiles": "CCBr",
            },
        ).scalar_one()
    assert prediction_count == 0
