"""Unit tests for the deployed reaction-prediction client."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

from tools.prediction.Rxn_predict_tool import (
    PredictionAPIError,
    PredictionConnectionError,
    PredictionTimeoutError,
    ReactionPredictor,
)


@pytest.fixture(autouse=True)
def _use_legacy_predictor_path(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("REACTION_T5V2_ENDPOINT", raising=False)


@pytest.fixture
def predictor(monkeypatch: pytest.MonkeyPatch) -> ReactionPredictor:
    monkeypatch.setenv("MODEL_ENDPOINT", "https://model.example")
    return ReactionPredictor(
        {
            "canonical_smiles": "N#[C-].CCBr.[Na+]",
            "original_smiles": "CCBr.[Na+].[C-]#N",
            "mechanism": "SN2",
            "conditions": {"solvent": "DMF", "temperature": "25 C"},
        }
    )


def test_payload_preserves_original_reactant_order(predictor: ReactionPredictor):
    payload = predictor.build_model_input()

    assert payload["reactants"] == "CCBr.[Na+].[C-]#N"
    assert payload["mechanism"] == "SN2"
    assert payload["solvent"] == "DMF"
    assert payload["temperature"] == "25 C"
    predictor.close()


def test_payload_ignores_unknown_condition_keys(predictor: ReactionPredictor):
    payload = predictor.build_model_input()

    assert "stirring_speed" not in payload
    predictor.close()


@pytest.mark.parametrize(
    ("request_data", "expected_message"),
    [
        ({"mechanism": "SN2"}, "reactant SMILES"),
        (
            {
                "canonical_smiles": "CCO",
                "mechanism": "Oxidation",
                "conditions": "temperature=25 C",
            },
            "conditions must be a mapping",
        ),
    ],
)
def test_invalid_model_request_is_rejected(
    monkeypatch: pytest.MonkeyPatch, request_data, expected_message
):
    monkeypatch.setenv("MODEL_ENDPOINT", "https://model.example")
    predictor = ReactionPredictor(request_data)

    with pytest.raises(ValueError, match=expected_message):
        predictor.build_model_input()

    predictor.close()


def test_payload_without_mechanism_is_accepted(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("MODEL_ENDPOINT", "https://model.example")
    predictor = ReactionPredictor(
        {"canonical_smiles": "CCO", "original_smiles": "CCO"}
    )

    payload = predictor.build_model_input()

    assert payload["reactants"] == "CCO"
    assert "mechanism" not in payload
    predictor.close()


def test_payload_folds_resolved_reagents_into_reactants(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("MODEL_ENDPOINT", "https://model.example")
    predictor = ReactionPredictor(
        {
            "canonical_smiles": "CCO",
            "original_smiles": "CCO",
            "mechanism": "Oxidation",
            "conditions": {"reagent": "PCC", "solvent": "DCM"},
        }
    )

    payload = predictor.build_model_input()

    assert payload["reactants"].startswith("CCO.")
    assert "Cr" in payload["reactants"]
    assert "ClCCl" not in payload["reactants"]
    assert payload["reagent"] == "PCC"

    result = predictor.postprocess({"prediction": "CC=O"})
    metadata = result["prediction_metadata"]
    assert metadata["model_reactants"] == payload["reactants"]
    assert metadata["resolved_reagents"]
    predictor.close()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0.82", 0.82),
        (0.5, 0.5),
        (None, None),
        ("not-a-number", None),
        (-0.2, None),
        (1.5, None),
        (float("nan"), None),
        (float("inf"), None),
    ],
)
def test_parse_confidence_preserves_only_genuine_values(raw, expected):
    parsed = ReactionPredictor._parse_confidence(raw)
    if expected is None:
        assert parsed is None
    else:
        assert parsed == pytest.approx(expected)


def test_postprocess_returns_standard_shape(predictor: ReactionPredictor):
    result = predictor.postprocess(
        {"prediction": "N#CCC", "confidence": "0.87"}
    )

    assert result["success"] is True
    assert result["prediction"] == "N#CCC"
    assert result["confidence"] == pytest.approx(0.87)
    assert result["mechanism"] == "SN2"
    assert result["prediction_metadata"]["conditions_provided"] is True
    assert result["prediction_metadata"]["used_external_context"] is False
    predictor.close()


def test_postprocess_keeps_missing_confidence_unknown(predictor: ReactionPredictor):
    result = predictor.postprocess({"prediction": "N#CCC"})

    assert result["confidence"] is None
    predictor.close()


def _mock_response(payload):
    response = Mock()
    response.raise_for_status.return_value = None
    response.json.return_value = payload
    return response


@pytest.mark.parametrize(
    "payload",
    [
        {"success": True},
        {"success": True, "prediction": ""},
        {"success": True, "prediction": 123},
        {"success": False},
        {"prediction": "CC=O"},
    ],
)
def test_malformed_model_success_payload_is_rejected(
    predictor: ReactionPredictor, payload
):
    predictor.session = Mock()
    predictor.session.post.return_value = _mock_response(payload)

    with pytest.raises(PredictionAPIError, match="Prediction"):
        predictor.call_model({"reactants": "CCO"})

    predictor.close()


def test_invalid_model_json_is_rejected(predictor: ReactionPredictor):
    response = Mock()
    response.raise_for_status.return_value = None
    response.json.side_effect = ValueError("not json")
    predictor.session = Mock()
    predictor.session.post.return_value = response

    with pytest.raises(PredictionAPIError, match="invalid JSON"):
        predictor.call_model({"reactants": "CCO"})

    predictor.close()


def test_http_error_is_mapped_to_domain_error(predictor: ReactionPredictor):
    response = Mock()
    response.status_code = 502
    response.raise_for_status.side_effect = requests.HTTPError(
        "bad gateway", response=response
    )
    predictor.session = Mock()
    predictor.session.post.return_value = response

    with pytest.raises(PredictionAPIError, match="HTTP 502"):
        predictor.call_model({"reactants": "CCO"})

    predictor.close()


def test_timeout_is_mapped_to_domain_error(predictor: ReactionPredictor):
    predictor.session = Mock()
    predictor.session.post.side_effect = requests.Timeout("timed out")

    with pytest.raises(PredictionTimeoutError):
        predictor.call_model({"reactants": "CCO"})

    predictor.close()


def test_connection_error_is_mapped_to_domain_error(predictor: ReactionPredictor):
    predictor.session = Mock()
    predictor.session.post.side_effect = requests.ConnectionError("refused")

    with pytest.raises(PredictionConnectionError):
        predictor.call_model({"reactants": "CCO"})

    predictor.close()


def test_health_check_returns_false_when_unreachable(predictor: ReactionPredictor):
    predictor.health_session = Mock()
    predictor.health_session.get.side_effect = requests.ConnectionError(
        "offline"
    )

    assert predictor.check_health() is False
    predictor.close()


def test_missing_endpoint_is_rejected(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("MODEL_ENDPOINT", raising=False)
    monkeypatch.setattr(
        "tools.prediction.Rxn_predict_tool.get_settings",
        lambda: SimpleNamespace(model_endpoint=""),
    )

    with pytest.raises(ValueError, match="MODEL_ENDPOINT"):
        ReactionPredictor({"canonical_smiles": "CCO", "mechanism": "SN2"})
