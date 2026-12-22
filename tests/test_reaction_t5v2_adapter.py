"""Mocked transport and normalization tests for the ReactionT5v2 adapter."""

from __future__ import annotations

import json
import logging
from unittest.mock import Mock

import pytest
import requests

from tools.prediction.reaction_t5v2_adapter import (
    PredictionAPIError,
    PredictionConnectionError,
    PredictionTimeoutError,
    ReactionT5v2Adapter,
    ReactionT5v2ConfigurationError,
    ReactionT5v2HTTPError,
    ReactionT5v2ResponseError,
    _safe_endpoint_identifier,
    format_conditions_as_reagent,
    resolve_reaction_t5v2_endpoint,
)

ENDPOINT = "https://t5v2.example"


@pytest.fixture(autouse=True)
def _clean_prediction_env(monkeypatch: pytest.MonkeyPatch):
    for name in (
        "REACTION_T5V2_ENDPOINT",
        "REACTION_T5V2_TIMEOUT",
        "REACTION_T5V2_NUM_BEAMS",
        "REACTION_T5V2_NUM_RETURN_SEQUENCES",
        "MODEL_ENDPOINT",
    ):
        monkeypatch.delenv(name, raising=False)


def _response(
    payload=None,
    *,
    status_code: int = 200,
    ok: bool = True,
    json_error: Exception | None = None,
    http_error: Exception | None = None,
):
    response = Mock()
    response.status_code = status_code
    response.ok = ok
    if http_error is not None:
        response.raise_for_status.side_effect = http_error
    else:
        response.raise_for_status.return_value = None
    if json_error is not None:
        response.json.side_effect = json_error
    else:
        response.json.return_value = payload
    return response


def _adapter(**overrides) -> ReactionT5v2Adapter:
    session = overrides.pop("session", None) or Mock()
    health_session = overrides.pop("health_session", None) or Mock()
    return ReactionT5v2Adapter(
        endpoint=overrides.pop("endpoint", ENDPOINT),
        timeout=overrides.pop("timeout", 12.5),
        num_beams=overrides.pop("num_beams", 5),
        num_return_sequences=overrides.pop("num_return_sequences", 5),
        session=session,
        health_session=health_session,
        **overrides,
    )


def test_resolve_endpoint_ignores_legacy_model_endpoint(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("MODEL_ENDPOINT", "https://old.modal.run")
    monkeypatch.setenv("REACTION_T5V2_ENDPOINT", "   ")

    assert resolve_reaction_t5v2_endpoint() == ""

    monkeypatch.delenv("REACTION_T5V2_ENDPOINT")
    assert resolve_reaction_t5v2_endpoint() == ""

    with pytest.raises(
        ReactionT5v2ConfigurationError, match="REACTION_T5V2_ENDPOINT"
    ):
        ReactionT5v2Adapter(session=Mock(), health_session=Mock())


def test_resolve_endpoint_uses_explicit_t5v2_environment(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("REACTION_T5V2_ENDPOINT", "https://t5v2.example///")

    assert resolve_reaction_t5v2_endpoint() == "https://t5v2.example"

    adapter = ReactionT5v2Adapter(session=Mock(), health_session=Mock())
    assert adapter.endpoint == "https://t5v2.example"
    assert adapter.base_url == "https://t5v2.example"
    assert adapter.health_url == "https://t5v2.example/health"
    assert (
        adapter.predict_endpoint
        == "https://t5v2.example/predict/forward"
    )


def test_adapter_reads_timeout_and_generation_settings_from_environment(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("REACTION_T5V2_TIMEOUT", "7.5")
    monkeypatch.setenv("REACTION_T5V2_NUM_BEAMS", "3")
    monkeypatch.setenv("REACTION_T5V2_NUM_RETURN_SEQUENCES", "4")

    adapter = ReactionT5v2Adapter(
        endpoint=ENDPOINT, session=Mock(), health_session=Mock()
    )

    assert adapter.timeout == 7.5
    assert adapter.num_beams == 3
    assert adapter.num_return_sequences == 4


@pytest.mark.parametrize(
    ("env_name", "value"),
    [
        ("REACTION_T5V2_TIMEOUT", "0"),
        ("REACTION_T5V2_TIMEOUT", "-1"),
        ("REACTION_T5V2_TIMEOUT", "abc"),
        ("REACTION_T5V2_TIMEOUT", "nan"),
        ("REACTION_T5V2_TIMEOUT", "inf"),
        ("REACTION_T5V2_NUM_BEAMS", "0"),
        ("REACTION_T5V2_NUM_BEAMS", "-2"),
        ("REACTION_T5V2_NUM_BEAMS", "abc"),
        ("REACTION_T5V2_NUM_BEAMS", "1.5"),
        ("REACTION_T5V2_NUM_RETURN_SEQUENCES", "0"),
        ("REACTION_T5V2_NUM_RETURN_SEQUENCES", "abc"),
    ],
)
def test_invalid_adapter_settings_are_rejected(
    monkeypatch: pytest.MonkeyPatch, env_name: str, value: str
):
    monkeypatch.setenv(env_name, value)

    with pytest.raises(ReactionT5v2ConfigurationError):
        ReactionT5v2Adapter(
            endpoint=ENDPOINT, session=Mock(), health_session=Mock()
        )


def test_build_payload_has_exact_confirmed_shape_and_ignores_rag():
    adapter = _adapter()
    request = {
        "reactants": "CCO",
        "conditions": {
            "unknown_flag": "keep",
            "temperature": "25 C",
            "solvent": "DMF",
        },
        "mechanism": "SN2",
        "retrieved_context": [
            {"content": "SECRET RAG PASSAGE", "source": "paper.pdf"}
        ],
        "pdf_context": ["C:/secret/path.pdf"],
        "document_ids": ["doc-secret"],
        "metadata": {"trace": "secret-trace"},
    }

    payload = adapter.build_payload(
        request, num_beams=5, num_return_sequences=5
    )

    assert payload == {
        "reactant": "CCO",
        "reagent": (
            "solvent: DMF; temperature: 25 C; unknown_flag: keep"
        ),
        "num_beams": 5,
        "num_return_sequences": 5,
    }
    assert set(payload) == {
        "reactant",
        "reagent",
        "num_beams",
        "num_return_sequences",
    }
    assert "SECRET" not in str(payload)
    assert "secret" not in str(payload)


def test_condition_formatting_preserves_all_fields():
    assert format_conditions_as_reagent({"reagent": "PCC"}) == "PCC"
    assert format_conditions_as_reagent({"reagents": ["NaCN", "DMF"]}) == (
        "NaCN, DMF"
    )
    assert format_conditions_as_reagent(
        {
            "pressure": "1 atm",
            "time": "2 h",
            "catalyst": "Pd/C",
            "temperature": "80 C",
        }
    ) == (
        "catalyst: Pd/C; temperature: 80 C; "
        "pressure: 1 atm; time: 2 h"
    )
    assert format_conditions_as_reagent({}) == ""
    assert format_conditions_as_reagent(None) == ""


def test_conditions_kwarg_is_supported_and_non_mapping_rejected():
    adapter = _adapter()

    assert adapter.build_payload(
        "CCO", conditions={"reagent": "PCC", "solvent": "DCM"}
    )["reagent"] == "PCC; solvent: DCM"

    with pytest.raises(ValueError, match="mapping"):
        adapter.build_payload("CCO", conditions="temperature=25 C")

    with pytest.raises(ValueError, match="mapping"):
        format_conditions_as_reagent(["PCC"])


def test_predict_forward_posts_confirmed_payload_and_normalizes_scores():
    adapter = _adapter()
    raw_response = {
        "task": "forward",
        "input": "CCO",
        "model": "ReactionT5v2-base",
        "predictions": [
            {"rank": 1, "smiles": "CC=O", "score": -0.12},
            {"rank": 2, "smiles": "C=C", "score": -1.5},
        ],
    }
    adapter.session.post.return_value = _response(raw_response)

    result = adapter.predict_forward(
        reactants="CCO",
        conditions={"reagent": "PCC"},
        retrieved_context=["SECRET RAG CONTEXT"],
        document_ids=["doc-1"],
        metadata={"trace": "secret"},
    )

    assert result == {
        "success": True,
        "model": "ReactionT5v2-base",
        "task": "forward",
        "candidates": [
            {"model_rank": 1, "smiles": "CC=O", "model_score": -0.12},
            {"model_rank": 2, "smiles": "C=C", "model_score": -1.5},
        ],
        "metadata": {"candidate_count": 2},
    }
    assert "confidence" not in result
    call = adapter.session.post.call_args
    assert call.args[0] == f"{ENDPOINT}/predict/forward"
    assert call.kwargs["json"] == {
        "reactant": "CCO",
        "reagent": "PCC",
        "num_beams": 5,
        "num_return_sequences": 5,
    }
    assert call.kwargs["timeout"] == 12.5
    assert "SECRET" not in str(call)
    assert "secret" not in str(call)


def test_parse_response_keeps_raw_model_scores_and_optional_metadata():
    adapter = _adapter()

    result = adapter.parse_response(
        {
            "predictions": [
                {"rank": 3, "smiles": "CCO", "score": -2},
                {"rank": 1, "smiles": "CC=O", "score": -0.25},
            ]
        }
    )

    assert result["success"] is True
    assert result["model"] is None
    assert result["task"] is None
    assert result["candidates"] == [
        {"model_rank": 3, "smiles": "CCO", "model_score": -2},
        {"model_rank": 1, "smiles": "CC=O", "model_score": -0.25},
    ]
    assert result["metadata"] == {"candidate_count": 2}


@pytest.mark.parametrize(
    "data",
    [
        None,
        [],
        "not a dict",
        {},
        {"predictions": []},
        {"predictions": "not-a-list"},
        {"predictions": ["not-a-dict"]},
        {"success": False, "predictions": []},
        {"predictions": [{"rank": 0, "smiles": "CCO", "score": -1.0}]},
        {"predictions": [{"rank": -1, "smiles": "CCO", "score": -1.0}]},
        {"predictions": [{"rank": True, "smiles": "CCO", "score": -1.0}]},
        {"predictions": [{"rank": 1.0, "smiles": "CCO", "score": -1.0}]},
        {
            "predictions": [
                {"rank": 1, "smiles": "CCO", "score": -1.0},
                {"rank": 1, "smiles": "CC=O", "score": -2.0},
            ]
        },
        {"predictions": [{"rank": 1, "smiles": "", "score": -1.0}]},
        {"predictions": [{"rank": 1, "smiles": 123, "score": -1.0}]},
        {"predictions": [{"rank": 1, "smiles": "CCO", "score": None}]},
        {"predictions": [{"rank": 1, "smiles": "CCO", "score": "-1.0"}]},
        {"predictions": [{"rank": 1, "smiles": "CCO", "score": True}]},
        {
            "predictions": [
                {"rank": 1, "smiles": "CCO", "score": float("nan")}
            ]
        },
        {
            "predictions": [
                {"rank": 1, "smiles": "CCO", "score": float("inf")}
            ]
        },
        {
            "predictions": [{"rank": 1, "smiles": "CCO", "score": -1.0}],
            "model": 123,
        },
        {
            "predictions": [{"rank": 1, "smiles": "CCO", "score": -1.0}],
            "task": 123,
        },
    ],
)
def test_malformed_response_body_is_structured_error(data):
    adapter = _adapter()

    with pytest.raises(ReactionT5v2ResponseError):
        adapter.parse_response(data)

    normalized = adapter.normalize_response(data)
    assert normalized["success"] is False
    assert normalized["candidates"] == []
    assert normalized["metadata"] == {"candidate_count": 0}
    assert normalized["error"] is not None
    assert normalized["error"]["type"] == "invalid_response"
    assert normalized["error"]["message"]


def test_predict_forward_returns_structured_error_for_malformed_payload():
    adapter = _adapter()
    adapter.session.post.return_value = _response({"predictions": []})

    result = adapter.predict_forward("CCO")

    assert result["success"] is False
    assert result["candidates"] == []
    assert result["metadata"] == {"candidate_count": 0}
    assert result["error"]["type"] == "invalid_response"
    assert "no predictions" in result["error"]["message"]


@pytest.mark.parametrize(
    ("side_effect", "expected_exception", "expected_type"),
    [
        (requests.Timeout("timed out"), PredictionTimeoutError, "timeout"),
        (TimeoutError("timed out"), PredictionTimeoutError, "timeout"),
        (
            requests.ConnectionError("refused"),
            PredictionConnectionError,
            "connection_error",
        ),
        (
            ConnectionError("refused"),
            PredictionConnectionError,
            "connection_error",
        ),
    ],
)
def test_transport_errors_return_structured_failures(
    side_effect, expected_exception, expected_type
):
    adapter = _adapter()
    adapter.session.post.side_effect = side_effect

    with pytest.raises(expected_exception):
        adapter.predict_or_raise("CCO")

    result = adapter.predict_forward("CCO")
    assert result["success"] is False
    assert result["candidates"] == []
    assert result["metadata"] == {"candidate_count": 0}
    assert result["error"]["type"] == expected_type


def test_http_error_preserves_status_code():
    adapter = _adapter()
    response = _response(status_code=502, ok=False)
    response.raise_for_status.side_effect = requests.HTTPError(
        "bad gateway", response=response
    )
    adapter.session.post.return_value = response

    with pytest.raises(ReactionT5v2HTTPError) as error:
        adapter.predict_or_raise("CCO")

    assert isinstance(error.value, PredictionAPIError)
    assert error.value.status_code == 502

    result = adapter.predict_forward("CCO")
    assert result["success"] is False
    assert result["error"]["type"] == "http_error"
    assert result["error"]["status_code"] == 502
    assert "HTTP 502" in result["error"]["message"]


@pytest.mark.parametrize("json_error", [ValueError("bad json"), TypeError("x")])
def test_invalid_json_is_reported_as_structured_failure(json_error):
    adapter = _adapter()
    adapter.session.post.return_value = _response(json_error=json_error)

    with pytest.raises(ReactionT5v2ResponseError) as error:
        adapter.predict_or_raise("CCO")

    assert error.value.error_type == "invalid_json"

    result = adapter.predict_forward("CCO")
    assert result["success"] is False
    assert result["error"]["type"] == "invalid_json"
    assert result["candidates"] == []


def test_non_object_json_is_reported_as_structured_failure():
    adapter = _adapter()
    adapter.session.post.return_value = _response(["not", "an", "object"])

    result = adapter.predict_forward("CCO")

    assert result["success"] is False
    assert result["error"]["type"] == "invalid_response"


def test_validation_errors_are_returned_as_structured_failures():
    adapter = _adapter()

    result = adapter.predict_forward("")

    assert result["success"] is False
    assert result["error"]["type"] == "validation_error"
    assert result["candidates"] == []


def test_health_checks_only_the_health_route():
    adapter = _adapter()
    adapter.health_session.get.return_value = _response({"status": "ok"})

    assert adapter.check_health(timeout=3) is True

    adapter.health_session.get.assert_called_once_with(
        f"{ENDPOINT}/health", timeout=3
    )
    assert adapter.session.post.call_count == 0


def test_health_returns_false_on_http_failure_or_connection_error():
    adapter = _adapter()
    adapter.health_session.get.return_value = _response(
        status_code=503, ok=False
    )
    assert adapter.check_health() is False

    adapter.health_session.get.side_effect = requests.ConnectionError(
        "offline"
    )
    assert adapter.check_health() is False


def test_probe_service_endpoints_uses_confirmed_get_routes():
    adapter = _adapter()
    adapter.health_session.get.return_value = _response({"status": "ok"})

    result = adapter.probe_service_endpoints(timeout=1.5)

    assert result == {
        "health": True,
        "root": True,
        "models": True,
        "v1_models": True,
    }
    urls = [
        call.args[0]
        for call in adapter.health_session.get.call_args_list
    ]
    assert urls == [
        f"{ENDPOINT}/health",
        f"{ENDPOINT}/",
        f"{ENDPOINT}/models",
        f"{ENDPOINT}/v1/models",
    ]
    assert adapter.session.post.call_count == 0


def test_probe_service_endpoints_isolates_individual_failures():
    adapter = _adapter()

    def fake_get(url, timeout=None):
        if url.endswith("/models"):
            raise requests.ConnectionError("no models route")
        if url.endswith("/v1/models"):
            return _response(status_code=404, ok=False)
        return _response({"status": "ok"})

    adapter.health_session.get.side_effect = fake_get

    assert adapter.probe_service_endpoints() == {
        "health": True,
        "root": True,
        "models": False,
        "v1_models": False,
    }


# ---------------------------------------------------------------------------
# Observability logging
# ---------------------------------------------------------------------------


_LOGGER_NAME = "tools.prediction.reaction_t5v2_adapter"


def _records(caplog: pytest.LogCaptureFixture, message: str):
    return [
        record
        for record in caplog.records
        if record.name == _LOGGER_NAME
        and record.getMessage() == message
    ]


def _caplog_dump(caplog: pytest.LogCaptureFixture) -> str:
    return "\n".join(
        f"{record.getMessage()} {record.__dict__}"
        for record in caplog.records
    )


def test_safe_endpoint_identifier_strips_credentials_path_query_and_fragment():
    assert (
        _safe_endpoint_identifier(
            "https://user:pass@t5v2.example:8443/secret/path"
            "?token=abc#frag"
        )
        == "https://t5v2.example:8443"
    )
    assert (
        _safe_endpoint_identifier("https://t5v2.example")
        == "https://t5v2.example"
    )
    assert _safe_endpoint_identifier("") == "<invalid-endpoint>"
    assert (
        _safe_endpoint_identifier("ftp://t5v2.example")
        == "<invalid-endpoint>"
    )


def test_predict_forward_logs_sanitized_observability_fields(
    caplog: pytest.LogCaptureFixture,
):
    caplog.set_level(logging.INFO, logger=_LOGGER_NAME)
    secret_endpoint = (
        "https://user:supersecret@t5v2.example:8443/api?token=sk-secret"
    )
    adapter = _adapter(endpoint=secret_endpoint)
    adapter.session.post.return_value = _response(
        {
            "task": "forward",
            "model": "ReactionT5v2-base",
            "predictions": [
                {"rank": 1, "smiles": "CC=O", "score": -0.12},
                {"rank": 2, "smiles": "C=C", "score": -1.5},
            ],
        }
    )

    result = adapter.predict_forward(
        reactants="CCBr.[Na+].[C-]#N",
        conditions={
            "reagent": "SECRET-REAGENT",
            "document_id": "doc-secret-123",
        },
    )

    assert result["success"] is True
    records = _records(caplog, "reaction_t5v2_request_completed")
    assert len(records) == 1
    record = records[0]
    assert record.levelno == logging.INFO
    assert record.endpoint == "https://t5v2.example:8443"
    assert record.route == "/predict/forward"
    assert record.method == "POST"
    assert record.status_code == 200
    assert record.candidate_count == 2
    assert record.outcome == "success"
    assert isinstance(record.duration_ms, (int, float))
    assert record.duration_ms >= 0

    log_dump = _caplog_dump(caplog)
    for sensitive in (
        "supersecret",
        "sk-secret",
        "CCBr",
        "SECRET-REAGENT",
        "doc-secret-123",
    ):
        assert sensitive not in log_dump


@pytest.mark.parametrize(
    ("side_effect", "expected_outcome", "expected_detail"),
    [
        (
            requests.Timeout("timed out with token=sk-secret"),
            "timeout",
            "Prediction API timed out.",
        ),
        (
            requests.ConnectionError(
                "refused https://user:supersecret@upstream.example"
            ),
            "connection_error",
            "Prediction API request failed.",
        ),
    ],
)
def test_predict_forward_logs_timeout_and_connection_failures_safely(
    caplog: pytest.LogCaptureFixture,
    side_effect,
    expected_outcome: str,
    expected_detail: str,
):
    caplog.set_level(logging.WARNING, logger=_LOGGER_NAME)
    adapter = _adapter()
    adapter.session.post.side_effect = side_effect

    result = adapter.predict_forward("CCO")

    assert result["success"] is False
    assert result["error"]["type"] == expected_outcome
    records = _records(caplog, "reaction_t5v2_request_failed")
    assert len(records) == 1
    record = records[0]
    assert record.levelno == logging.WARNING
    assert record.endpoint == ENDPOINT
    assert record.route == "/predict/forward"
    assert record.method == "POST"
    assert getattr(record, "status_code", None) is None
    assert record.outcome == expected_outcome
    assert record.error_type == expected_outcome
    assert record.candidate_count == 0
    assert record.detail == expected_detail
    assert isinstance(record.duration_ms, (int, float))
    assert record.duration_ms >= 0

    log_dump = _caplog_dump(caplog)
    assert "sk-secret" not in log_dump
    assert "supersecret" not in log_dump


def test_predict_forward_logs_http_error_status_without_response_body(
    caplog: pytest.LogCaptureFixture,
):
    caplog.set_level(logging.WARNING, logger=_LOGGER_NAME)
    adapter = _adapter()
    response = _response(status_code=503, ok=False)
    response.raise_for_status.side_effect = requests.HTTPError(
        "upstream body secret=sk-secret", response=response
    )
    adapter.session.post.return_value = response

    result = adapter.predict_forward("CCO")

    assert result["success"] is False
    assert result["error"]["type"] == "http_error"
    records = _records(caplog, "reaction_t5v2_request_failed")
    assert len(records) == 1
    record = records[0]
    assert record.outcome == "http_error"
    assert record.error_type == "http_error"
    assert record.status_code == 503
    assert record.candidate_count == 0
    assert record.detail == "Prediction API returned HTTP 503."
    assert "sk-secret" not in _caplog_dump(caplog)


def test_predict_forward_logs_invalid_response_details_without_body(
    caplog: pytest.LogCaptureFixture,
):
    caplog.set_level(logging.WARNING, logger=_LOGGER_NAME)
    adapter = _adapter()
    adapter.session.post.return_value = _response(
        {
            "predictions": [
                {
                    "rank": 0,
                    "smiles": "SECRET-SMILES",
                    "score": -1.0,
                }
            ]
        }
    )

    result = adapter.predict_forward("CCO")

    assert result["success"] is False
    assert result["error"]["type"] == "invalid_response"
    records = _records(caplog, "reaction_t5v2_request_failed")
    assert len(records) == 1
    record = records[0]
    assert record.outcome == "invalid_response"
    assert record.error_type == "invalid_response"
    assert record.status_code == 200
    assert record.candidate_count == 0
    assert "predictions[0].rank" in record.detail
    assert "SECRET-SMILES" not in _caplog_dump(caplog)


def test_predict_forward_logs_invalid_json_with_http_status(
    caplog: pytest.LogCaptureFixture,
):
    caplog.set_level(logging.WARNING, logger=_LOGGER_NAME)
    adapter = _adapter()
    adapter.session.post.return_value = _response(
        status_code=200, json_error=ValueError("SECRET-RESPONSE-BODY")
    )

    result = adapter.predict_forward("CCO")

    assert result["success"] is False
    assert result["error"]["type"] == "invalid_json"
    records = _records(caplog, "reaction_t5v2_request_failed")
    assert len(records) == 1
    record = records[0]
    assert record.outcome == "invalid_json"
    assert record.error_type == "invalid_json"
    assert record.status_code == 200
    assert record.candidate_count == 0
    assert "invalid JSON" in record.detail
    assert "SECRET-RESPONSE-BODY" not in _caplog_dump(caplog)


def test_health_failure_logs_warning_without_exception_details(
    caplog: pytest.LogCaptureFixture,
):
    caplog.set_level(logging.WARNING, logger=_LOGGER_NAME)
    adapter = _adapter()
    adapter.health_session.get.side_effect = requests.Timeout(
        "timed out with token=sk-secret"
    )

    assert adapter.check_health() is False
    records = _records(caplog, "reaction_t5v2_health_failed")
    assert len(records) == 1
    record = records[0]
    assert record.levelno == logging.WARNING
    assert record.endpoint == ENDPOINT
    assert record.route == "/health"
    assert record.method == "GET"
    assert record.outcome == "timeout"
    assert getattr(record, "status_code", None) is None
    assert record.detail == "Health check timed out."
    assert "sk-secret" not in _caplog_dump(caplog)


def test_json_formatter_exposes_adapter_observability_fields():
    from middleware.logging import JsonFormatter

    record = logging.LogRecord(
        _LOGGER_NAME,
        logging.INFO,
        __file__,
        1,
        "reaction_t5v2_request_completed",
        (),
        None,
    )
    record.endpoint = "https://t5v2.example"
    record.route = "/predict/forward"
    record.method = "POST"
    record.status_code = 200
    record.duration_ms = 42.5
    record.candidate_count = 2
    record.outcome = "success"

    formatted = json.loads(JsonFormatter().format(record))
    assert formatted["message"] == "reaction_t5v2_request_completed"
    assert formatted["endpoint"] == "https://t5v2.example"
    assert formatted["route"] == "/predict/forward"
    assert formatted["status_code"] == 200
    assert formatted["duration_ms"] == 42.5
    assert formatted["candidate_count"] == 2
    assert formatted["outcome"] == "success"
