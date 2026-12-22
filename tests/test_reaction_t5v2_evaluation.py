"""Tests for the ReactionT5v2 live/golden evaluation harness.

All HTTP servers in this module are local deterministic stubs. These tests
verify the harness mechanics and metric definitions only; they are not live
model tests and must not be reported as actual ReactionT5v2 results.
"""

from __future__ import annotations

import json
import socket
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

import pytest

from tools.prediction.evaluation import (
    build_golden_request,
    compute_golden_metrics,
    evaluate_record_result,
    load_golden_dataset,
    run_evaluation,
    run_transport_checks,
    sanitize_endpoint,
    validate_endpoint,
)


def _write_json_response(
    handler: BaseHTTPRequestHandler, status_code: int, payload: Any
) -> None:
    data = json.dumps(payload).encode("utf-8")
    handler.send_response(status_code)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(data)))
    handler.end_headers()
    handler.wfile.write(data)


@contextmanager
def _stub_model_server(
    predict_handler: Callable[[dict[str, Any]], Any],
):
    calls: dict[str, Any] = {"health": [], "predict": []}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/health":
                calls["health"].append(self.path)
                _write_json_response(
                    self, 200, {"status": "ok", "service": "local-stub"}
                )
                return
            _write_json_response(self, 404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            if self.path != "/predict/forward":
                _write_json_response(self, 404, {"error": "not found"})
                return
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length) or b"{}")
            calls["predict"].append(payload)
            status_code, body = predict_handler(payload)
            _write_json_response(self, status_code, body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.05},
        daemon=True,
    )
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", calls
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _unused_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _stub_predict(payload: dict[str, Any]) -> tuple[int, Any]:
    reagent = payload.get("reagent", "")
    if "PCC" in reagent or payload.get("reactant", "").startswith("CCO"):
        return 200, {
            "task": "forward",
            "model": "ReactionT5v2-local-stub",
            "predictions": [
                {"rank": 1, "smiles": "CCO", "score": -0.10},
                {"rank": 2, "smiles": "CC=O", "score": -0.20},
                {"rank": 3, "smiles": "O=CC", "score": -0.30},
                {"rank": 4, "smiles": "not a smiles", "score": -0.40},
            ],
        }
    return 200, {
        "task": "forward",
        "model": "ReactionT5v2-local-stub",
        "predictions": [
            {"rank": 1, "smiles": "CCC=O", "score": -0.50},
            {"rank": 2, "smiles": "CCN", "score": -0.60},
        ],
    }


def _mini_golden_dataset() -> list[dict[str, Any]]:
    return [
        {
            "reaction_id": "STUB_001",
            "reactant_smiles": ["CCO"],
            "canonical_reactant_smiles": ["CCO"],
            "product_smiles": "CC=O",
            "canonical_product_smiles": "CC=O",
            "reagents": ["PCC"],
            "catalysts": [],
            "solvents": ["DCM"],
            "conditions": {"temperature": "25 C"},
            "reaction_type": "oxidation",
            "requires_manual_verification": False,
        },
        {
            "reaction_id": "STUB_002",
            "reactant_smiles": ["CCN"],
            "canonical_reactant_smiles": ["CCN"],
            "product_smiles": "CC=O",
            "canonical_product_smiles": "CC=O",
            "reagents": [],
            "catalysts": [],
            "solvents": [],
            "conditions": {},
            "reaction_type": "oxidation",
            "requires_manual_verification": False,
        },
    ]


def test_endpoint_sanitization_and_validation():
    assert (
        validate_endpoint("http://models.local:8000/")
        == "http://models.local:8000"
    )
    assert (
        sanitize_endpoint(
            "http://user:secret@models.local:8000/base?token=abc#frag"
        )
        == "http://models.local:8000/base"
    )

    with pytest.raises(ValueError, match="credentials"):
        validate_endpoint("http://user:secret@models.local:8000")
    with pytest.raises(ValueError, match="base URL"):
        validate_endpoint("models.local:8000")
    with pytest.raises(ValueError, match="query or fragment"):
        validate_endpoint("http://models.local:8000/?token=abc")


def test_missing_endpoint_is_reported_blocked_without_network_calls(
    tmp_path, monkeypatch
):
    import tools.prediction.evaluation as evaluation

    def fail_if_called(*args, **kwargs):
        raise AssertionError("network helper must not run without endpoint")

    monkeypatch.setattr(evaluation, "_run_health_check", fail_if_called)
    monkeypatch.setattr(evaluation, "_run_prediction_request", fail_if_called)

    summary = run_evaluation(
        endpoint=None,
        mode="all",
        output_dir=tmp_path,
    )

    assert summary["status"] == "blocked"
    assert "blocked" in summary["blocked_reason"].lower()
    assert "No network requests were made" in summary["blocked_reason"]
    assert summary["endpoint"] is None
    assert (tmp_path / "run_summary.json").exists()
    assert (tmp_path / "run_report.md").exists()
    assert not (tmp_path / "live_health.json").exists()
    assert not (tmp_path / "golden_evaluation.json").exists()


def test_endpoint_with_credentials_is_blocked_and_not_leaked(tmp_path):
    summary = run_evaluation(
        endpoint="http://user:super-secret@models.local:8000",
        mode="live",
        output_dir=tmp_path,
    )

    assert summary["status"] == "blocked"
    assert "credentials" in summary["blocked_reason"]
    saved = (tmp_path / "run_summary.json").read_text(encoding="utf-8")
    report = (tmp_path / "run_report.md").read_text(encoding="utf-8")
    assert "super-secret" not in saved
    assert "super-secret" not in report


def test_unreachable_endpoint_does_not_assume_model_availability(
    tmp_path,
):
    port = _unused_local_port()
    summary = run_evaluation(
        endpoint=f"http://127.0.0.1:{port}",
        mode="all",
        output_dir=tmp_path,
        timeout=1.0,
    )

    assert summary["status"] == "completed_with_failures"
    assert summary["live_checks"]["endpoint_reachable"] is False
    assert summary["live_checks"]["passed"] is False
    health_check = next(
        check
        for check in summary["live_checks"]["checks"]
        if check["name"] == "health_endpoint_ok"
    )
    assert health_check["passed"] is False
    assert summary["golden_evaluation"]["status"] == "skipped"
    saved = json.loads(
        (tmp_path / "live_health.json").read_text(encoding="utf-8")
    )
    assert saved["exchanges"][0]["error_type"] in {
        "ConnectionError",
        "ConnectTimeout",
    }
    assert saved["exchanges"][0]["status_code"] is None


def test_golden_request_preserves_reactants_and_conditions_without_mechanism():
    records = load_golden_dataset(
        Path(__file__).parents[1]
        / "tests"
        / "golden_dataset"
        / "reactions.json"
    )
    assert len(records) == 15
    record = records[0]
    request = build_golden_request(record)

    assert request["canonical_smiles"] == ".".join(
        record["canonical_reactant_smiles"]
    )
    assert request["original_smiles"] == request["canonical_smiles"]
    assert request["mechanism"] is None
    assert request["conditions"]["reagents"] == record["reagents"]
    assert request["metadata"]["reaction_id"] == record["reaction_id"]


def test_golden_metrics_distinguish_validity_from_accuracy():
    record_results = [
        {
            "status": "predicted",
            "exact_product_match": False,
            "canonical_smiles_match": True,
            "top_1_match": False,
            "top_3_match": True,
            "top_5_match": True,
            "top_k_match": True,
            "correct_selection": True,
            "candidate_counts": {
                "total": 4,
                "chemical_valid": 2,
                "invalid": 2,
                "duplicate": 1,
                "reactant_duplicate": 1,
            },
        },
        {
            "status": "predicted",
            "exact_product_match": False,
            "canonical_smiles_match": False,
            "top_1_match": False,
            "top_3_match": False,
            "top_5_match": False,
            "top_k_match": False,
            "correct_selection": False,
            "candidate_counts": {
                "total": 2,
                "chemical_valid": 1,
                "invalid": 1,
                "duplicate": 0,
                "reactant_duplicate": 0,
            },
        },
    ]

    metrics = compute_golden_metrics(record_results, top_k=5)

    assert metrics["total_records"] == 2
    assert metrics["exact_product_match_rate"] == 0.0
    assert metrics["canonical_smiles_match_rate"] == 0.5
    assert metrics["top_1_accuracy"] == 0.0
    assert metrics["top_3_accuracy"] == 0.5
    assert metrics["top_5_accuracy"] == 0.5
    assert metrics["top_k_accuracy"] == 0.5
    assert metrics["total_candidates"] == 6
    assert metrics["chemically_valid_candidates"] == 3
    assert metrics["invalid_candidates"] == 3
    assert metrics["duplicate_candidates"] == 1
    assert metrics["chemical_validity_rate"] == 0.5
    assert metrics["invalid_candidate_rate"] == 0.5
    assert metrics["duplicate_candidate_rate"] == pytest.approx(1 / 6)
    assert metrics["correct_selection_count"] == 1
    assert metrics["correct_selection_rate"] == 0.5
    assert metrics["chemical_validity_is_not_prediction_accuracy"] is True
    assert metrics["model_scores_are_calibrated_confidence"] is False


def test_evaluate_record_result_never_selects_rejected_candidate():
    record = _mini_golden_dataset()[0]
    metadata = {
        "selected_model_rank": None,
        "selected_canonical_smiles": None,
        "candidates": [
            {
                "model_rank": 1,
                "smiles": "CCO",
                "model_score": -0.1,
                "canonical_smiles": "CCO",
                "chemical_valid": False,
                "rejected": True,
                "rejection_reason": "no_reaction: product matches reactant CCO",
                "validation_results": {"is_reactant_duplicate": True},
                "is_duplicate": False,
            }
        ],
    }
    result = evaluate_record_result(
        record,
        prediction=None,
        metadata=metadata,
        error={"error_type": "api_error", "message": "No valid candidate"},
        top_k=5,
    )

    assert result["status"] == "no_valid_candidate"
    assert result["prediction"] is None
    assert result["correct_selection"] is False
    assert result["canonical_smiles_match"] is False
    assert result["candidate_counts"]["invalid"] == 1
    assert result["candidate_counts"]["reactant_duplicate"] == 1


def test_harness_all_mode_against_local_stub_saves_artifacts(tmp_path):
    dataset_path = tmp_path / "golden_stub.json"
    dataset_path.write_text(
        json.dumps(_mini_golden_dataset()), encoding="utf-8"
    )
    output_dir = tmp_path / "artifacts"

    with _stub_model_server(_stub_predict) as (model_url, calls):
        summary = run_evaluation(
            endpoint=model_url,
            mode="all",
            output_dir=output_dir,
            timeout=2.0,
            num_beams=5,
            num_return_sequences=5,
            top_k=5,
            dataset_path=dataset_path,
        )

    # This is a deterministic local-stub run, not an actual model result.
    assert summary["status"] == "completed"
    assert summary["endpoint"] == model_url
    assert summary["endpoint_includes_credentials"] is False
    assert summary["live_checks"]["passed"] is True
    assert summary["transport_checks"]["passed"] is True
    assert len(calls["predict"]) == 3  # 1 live check + 2 golden records
    assert len(calls["health"]) == 1

    # Live representative payload contract and validation metadata.
    live_payload = calls["predict"][0]
    assert set(live_payload) == {
        "reactant",
        "reagent",
        "num_beams",
        "num_return_sequences",
    }
    assert live_payload["reactant"] == "CCO"
    assert live_payload["reagent"] == "PCC"
    golden_pc_payload = calls["predict"][1]
    assert "PCC" in golden_pc_payload["reagent"]
    assert "DCM" in golden_pc_payload["reagent"]

    live_raw = json.loads(
        (output_dir / "live_predict_forward_raw.json").read_text(
            encoding="utf-8"
        )
    )
    assert live_raw["exchanges"][0]["url"].endswith("/predict/forward")
    assert live_raw["exchanges"][0]["status_code"] == 200
    assert len(live_raw["exchanges"][0]["response_json"]["predictions"]) == 4
    assert live_raw["raw_predictions"][0]["score"] == -0.10

    live_validation = json.loads(
        (output_dir / "live_predict_forward_validation.json").read_text(
            encoding="utf-8"
        )
    )
    rows = live_validation["prediction_metadata"]["candidates"]
    assert len(rows) == 4
    assert rows[0]["rejected"] is True
    assert rows[0]["chemical_valid"] is False
    assert "no_reaction" in rows[0]["rejection_reason"]
    assert rows[1]["chemical_valid"] is True
    assert rows[2]["is_duplicate"] is True
    assert rows[2]["duplicate_of_rank"] == 2
    assert rows[3]["rejected"] is True

    health_json = json.loads(
        (output_dir / "live_health.json").read_text(encoding="utf-8")
    )
    assert health_json["healthy"] is True
    assert health_json["exchanges"][0]["response_json"]["status"] == "ok"

    transport = json.loads(
        (output_dir / "live_transport_checks.json").read_text(encoding="utf-8")
    )
    assert transport["connection_error"]["passed"] is True
    assert transport["timeout"]["passed"] is True
    assert transport["actual_model_endpoint_used"] is False

    golden_raw = json.loads(
        (output_dir / "golden_raw_responses.json").read_text(encoding="utf-8")
    )
    assert len(golden_raw["records"]) == 2
    first_exchange = golden_raw["records"][0]["exchanges"][0]
    assert first_exchange["status_code"] == 200
    assert first_exchange["response_json"]["predictions"][1]["score"] == -0.20
    assert first_exchange["request_json"]["num_beams"] == 5
    assert first_exchange["request_json"]["num_return_sequences"] == 5

    golden_validation = json.loads(
        (output_dir / "golden_validation_results.json").read_text(
            encoding="utf-8"
        )
    )
    assert len(golden_validation["records"]) == 2
    for record in golden_validation["records"]:
        assert record["confidence"] is None
    first_meta = golden_validation["records"][0]["prediction_metadata"]
    assert len(first_meta["candidates"]) == 4
    assert first_meta["candidate_validation"]["selected_model_rank"] == 2
    assert first_meta["candidate_validation"]["no_valid_candidate"] is False

    golden_eval = json.loads(
        (output_dir / "golden_evaluation.json").read_text(encoding="utf-8")
    )
    metrics = golden_eval["metrics"]
    assert metrics["total_records"] == 2
    assert metrics["successful_predictions"] == 2
    assert metrics["exact_product_match_rate"] == 0.5
    assert metrics["canonical_smiles_match_rate"] == 0.5
    assert metrics["top_1_accuracy"] == 0.0
    assert metrics["top_3_accuracy"] == 0.5
    assert metrics["top_5_accuracy"] == 0.5
    assert metrics["top_k_accuracy"] == 0.5
    assert metrics["total_candidates"] == 6
    assert metrics["chemically_valid_candidates"] == 3
    assert metrics["invalid_candidates"] == 3
    assert metrics["duplicate_candidates"] == 1
    assert metrics["chemical_validity_rate"] == 0.5
    assert metrics["invalid_candidate_rate"] == 0.5
    assert metrics["duplicate_candidate_rate"] == pytest.approx(1 / 6)
    assert metrics["correct_selection_rate"] == 0.5
    assert metrics["model_scores_are_calibrated_confidence"] is False
    assert "calibrated probabilities" in metrics["model_scores_note"]
    assert golden_eval["records"][0]["prediction"] == "CC=O"
    assert golden_eval["records"][0]["selected_model_score_raw"] == -0.20
    assert golden_eval["records"][1]["prediction"] == "CCC=O"
    assert golden_eval["records"][1]["correct_selection"] is False
    assert golden_eval["records"][0]["candidate_counts"] == {
        "total": 4,
        "chemical_valid": 2,
        "invalid": 2,
        "duplicate": 1,
        "reactant_duplicate": 1,
    }

    for expected_file in (
        "run_summary.json",
        "run_report.md",
        "live_health.json",
        "live_predict_forward_raw.json",
        "live_predict_forward_validation.json",
        "live_transport_checks.json",
        "golden_raw_responses.json",
        "golden_validation_results.json",
        "golden_evaluation.json",
    ):
        assert (output_dir / expected_file).exists(), expected_file
    report = (output_dir / "run_report.md").read_text(encoding="utf-8")
    assert "Local" not in report  # report does not claim stub is live model
    assert model_url in report
    assert "model_score" in report


def test_transport_checks_cover_connection_error_and_timeout():
    result = run_transport_checks(timeout=1.0)

    assert result["connection_error"]["passed"] is True
    assert result["connection_error"]["result"]["error"]["type"] == (
        "connection_error"
    )
    assert result["timeout"]["passed"] is True
    assert result["timeout"]["result"]["error"]["type"] == "timeout"
    assert result["actual_model_endpoint_used"] is False
