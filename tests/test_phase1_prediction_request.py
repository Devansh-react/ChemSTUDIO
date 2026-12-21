"""Phase 1 request-contract tests: mechanism is optional and never inferred."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

import agents.predictor as predictor_module
from graph.state import create_prediction_state
from schemas.request import PredictionRequest


def test_prediction_request_accepts_reactants_without_mechanism():
    request = PredictionRequest(reactants="CCO")

    assert request.reactants == "CCO"
    assert request.mechanism is None
    assert request.conditions == {}
    assert request.pdf_context == []
    assert request.document_ids == []
    assert request.metadata == {}


def test_prediction_request_preserves_legacy_fields():
    request = PredictionRequest(
        reactants="CCBr.[Na+].[C-]#N",
        mechanism="SN2",
        conditions={"solvent": "DMF"},
        pdf_context=["legacy.pdf"],
        document_ids=["00000000-0000-0000-0000-000000000001"],
        metadata={"origin": "ui"},
    )

    assert request.mechanism == "SN2"
    assert request.conditions == {"solvent": "DMF"}
    assert request.pdf_context == ["legacy.pdf"]
    assert request.document_ids == [
        "00000000-0000-0000-0000-000000000001"
    ]
    assert request.metadata == {"origin": "ui"}


def test_prediction_request_still_requires_reactants():
    with pytest.raises(ValidationError):
        PredictionRequest(mechanism="SN2")

    with pytest.raises(ValidationError):
        PredictionRequest()


def test_prediction_state_accepts_missing_mechanism_without_inference():
    state = create_prediction_state("CCO", {"solvent": "DMF"})

    assert state["smiles"] == "CCO"
    assert state["mechanism"] is None
    assert state["conditions"] == {"solvent": "DMF"}


class _FakePredictor:
    received_request: dict | None = None

    def __init__(self, request):
        type(self).received_request = request

    def predict(self):
        return {
            "success": True,
            "prediction": "CC=O",
            "confidence": None,
            "mechanism": None,
            "prediction_metadata": {
                "model": "fake-t5v2",
                "version": "test",
                "timestamp": "2026-01-01T00:00:00",
                "used_external_context": False,
                "conditions_provided": False,
                "model_reactants": "CCO",
                "resolved_reagents": [],
            },
        }

    def close(self):
        pass


def test_predict_reaction_does_not_require_or_infer_mechanism(monkeypatch):
    monkeypatch.setenv("ENABLE_LLM_PREDICTION_FALLBACK", "0")
    monkeypatch.setattr(
        predictor_module, "ReactionPredictor", _FakePredictor
    )
    _FakePredictor.received_request = None
    state = create_prediction_state("CCO", {})
    state["canonical_smiles"] = "CCO"

    result = predictor_module.predict_reaction(state)

    assert _FakePredictor.received_request is not None
    assert _FakePredictor.received_request["mechanism"] is None
    assert result["status"] == "predicted"
    assert result["prediction"] == "CC=O"
    assert result["mechanism"] is None
    assert result["confidence"] is None
    assert "prediction_failure" not in result
