"""Mechanism input is optional and advisory throughout verification/retries.

Absent mechanism must not call the mechanism verifier with an empty string,
must not be reported as a verification failure, and must not trigger
predictor or retriever retries. Supplied mechanisms keep the existing
``>= 0.50`` validation threshold and retry behavior.
"""

from __future__ import annotations

import pytest

import agents.verifier as verifier
from graph.state import create_prediction_state
from middleware.interrupts import require_human_review
from middleware.post_review import require_post_prediction_review
from middleware.retry import should_retry_prediction


def _prediction_state(
    *,
    mechanism: str | None,
    retrieved_context: list[dict] | None = None,
) -> dict:
    state = create_prediction_state("CCO", {"temperature": "25 C"}, mechanism)
    state["canonical_smiles"] = "CCO"
    state["prediction"] = "CC=O"
    state["confidence"] = None
    state["prediction_metadata"] = {"model": "test-model", "version": "1"}
    state["retrieved_context"] = retrieved_context or []
    state["warnings"] = []
    return state


@pytest.mark.parametrize("mechanism", [None, "", "   "])
def test_absent_mechanism_is_advisory_not_a_failure(monkeypatch, mechanism):
    def _unexpected(*args, **kwargs):  # pragma: no cover - should not run
        raise AssertionError(
            "mechanism/context verifier must not run without a mechanism"
        )

    monkeypatch.setattr(verifier, "validate_mechanism", _unexpected)
    monkeypatch.setattr(verifier, "verify_prediction_with_context", _unexpected)

    state = _prediction_state(
        mechanism=mechanism,
        retrieved_context=[{"content": "Oxidation with PCC."}],
    )

    result = verifier.verifier_agent(state)

    assert result["validation_results"]["product_validation"] is True
    assert result["validation_results"]["mechanism_validation"] is None
    assert result["validation_results"]["retrieved_context_validation"] is None
    assert result["validation_scores"]["mechanism_score"] is None
    assert result["validation_scores"]["context_score"] is None
    assert result["status"] == "verified"
    assert result["verification_status"] == "verified"

    metadata = result["verification_metadata"]
    assert metadata["mechanism_validation_status"] == "not_applicable"
    assert metadata["retrieved_context_validation_status"] == "not_applicable"
    assert metadata["mechanism_validation_advisory"]
    assert metadata["retrieved_context_validation_advisory"]

    next_state = dict(state)
    next_state.update(result)
    decision = should_retry_prediction(next_state)
    assert decision["retry"] is False
    assert decision["target"] == "none"

    assert require_post_prediction_review(next_state)["interrupt"] is False
    assert require_human_review(next_state)["interrupt"] is False


def test_supplied_mechanism_keeps_existing_validation_behavior(monkeypatch):
    calls: list[tuple] = []

    def _context_score(mechanism, context, confidence):
        calls.append(("context", mechanism))
        return 0.8

    def _mechanism_score(reactant, conditions, mechanism, output, context):
        calls.append(("mechanism", mechanism))
        return 0.75

    monkeypatch.setattr(
        verifier, "verify_prediction_with_context", _context_score
    )
    monkeypatch.setattr(verifier, "validate_mechanism", _mechanism_score)

    state = _prediction_state(
        mechanism="Oxidation",
        retrieved_context=[{"content": "Oxidation with PCC."}],
    )
    result = verifier.verifier_agent(state)

    assert ("context", "Oxidation") in calls
    assert ("mechanism", "Oxidation") in calls
    assert result["validation_results"]["mechanism_validation"] is True
    assert result["validation_results"]["retrieved_context_validation"] is True
    assert result["validation_scores"]["mechanism_score"] == pytest.approx(0.75)
    assert result["validation_scores"]["context_score"] == pytest.approx(0.8)

    metadata = result["verification_metadata"]
    assert metadata["mechanism_validation_status"] == "passed"
    assert metadata["retrieved_context_validation_status"] == "passed"
    assert metadata["mechanism_validation_advisory"] is None
    assert metadata["retrieved_context_validation_advisory"] is None


def test_supplied_low_mechanism_score_still_fails_and_retries(monkeypatch):
    monkeypatch.setattr(
        verifier, "verify_prediction_with_context", lambda *a, **k: 0.9
    )
    monkeypatch.setattr(
        verifier, "validate_mechanism", lambda *a, **k: 0.49
    )

    state = _prediction_state(
        mechanism="SN2",
        retrieved_context=[{"content": "SN2 context."}],
    )
    result = verifier.verifier_agent(state)

    assert result["validation_results"]["mechanism_validation"] is False
    assert result["validation_scores"]["mechanism_score"] == pytest.approx(0.49)
    assert (
        result["verification_metadata"]["mechanism_validation_status"]
        == "failed"
    )

    next_state = dict(state)
    next_state.update(result)
    decision = should_retry_prediction(next_state)
    assert decision["retry"] is True
    assert decision["target"] == "predictor"
    assert decision["reason"] == "Mechanism validation failed."
