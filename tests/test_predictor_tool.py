"""Unit tests for the deployed reaction-prediction client."""

from __future__ import annotations

from unittest.mock import Mock

import pytest
import requests

from tools.prediction.Rxn_predict_tool import (
    PredictionConnectionError,
    PredictionTimeoutError,
    ReactionPredictor,
)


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
        (None, 0.0),
        ("not-a-number", 0.0),
        (-0.2, 0.0),
        (1.5, 1.0),
        (float("nan"), 0.0),
        (float("inf"), 0.0),
    ],
)
def test_parse_confidence_is_clamped(raw, expected):
    assert ReactionPredictor._parse_confidence(raw) == pytest.approx(expected)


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
    predictor.session = Mock()
    predictor.session.get.side_effect = requests.ConnectionError("offline")

    assert predictor.check_health() is False
    predictor.close()


def test_missing_endpoint_is_rejected(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("MODEL_ENDPOINT", raising=False)

    with pytest.raises(ValueError, match="MODEL_ENDPOINT"):
        ReactionPredictor({"canonical_smiles": "CCO", "mechanism": "SN2"})
