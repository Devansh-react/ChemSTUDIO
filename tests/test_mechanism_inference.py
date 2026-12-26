"""Tests for deterministic mechanism inference (Final Prototype).

Covers SN1, SN2, Oxidation, unknown, and uncertain outcomes, including
evidence/reasoning and the explicit separation between inference and
validation.
"""

from __future__ import annotations

import pytest

import agents.mechanism_inference as mechanism_module
from agents.mechanism_inference import _infer_mechanism, mechanism_inference_agent
from graph.state import create_prediction_state


def _state(
    reactants: str,
    product: str | None,
    conditions: dict | None = None,
    mechanism: str | None = None,
):
    state = create_prediction_state(reactants, conditions or {}, mechanism)
    state["canonical_smiles"] = reactants
    state["prediction"] = product
    return state


def test_sn2_primary_halide_strong_nucleophile_aprotic_solvent():
    result = _infer_mechanism(
        "CCBr",
        "CCC#N",
        {"reagent": "NaCN", "solvent": "DMF"},
        "SN2 nucleophilic substitution",
    )

    assert result["mechanism"] == "SN2"
    assert result["confidence_level"] == "high"
    assert result["factors"]["has_halide_leaving_group"] is True
    assert result["factors"]["substrate_classification"] == "primary"
    assert result["factors"]["strong_nucleophile"] is True
    assert result["factors"]["polar_aprotic_solvent"] is True
    assert result["evidence"]
    assert "SN2" in result["reasoning"]
    assert result["candidate_scores"]["SN2"]["score"] > 0
    assert set(result["candidate_scores"]) == {"SN1", "SN2", "Oxidation"}
    assert result["user_hint"] == "SN2"
    assert result["hint_agreement"] is True
    # Inference is never validation.
    assert result["inference_only"] is True
    assert result["not_validation"] is True


def test_sn1_tertiary_halide_polar_protic_weak_nucleophile():
    result = _infer_mechanism(
        "CC(C)(C)Br",
        "CC(C)(C)O",
        {"solvent": "EtOH", "reagent": "H2O"},
        None,
    )

    assert result["mechanism"] == "SN1"
    assert result["confidence_level"] == "high"
    assert result["factors"]["substrate_classification"] == "tertiary"
    assert result["factors"]["polar_protic_solvent"] is True
    assert result["factors"]["weak_nucleophile"] is True
    assert any(
        "tertiary substrate" in reason.lower()
        for reason in result["candidate_scores"]["SN1"]["reasons"]
    )
    assert "SN1" in result["reasoning"]


def test_oxidation_alcohol_with_oxidant_to_carbonyl():
    result = _infer_mechanism(
        "CCO",
        "CC=O",
        {"oxidant": "PCC"},
        "alcohol oxidation",
    )

    assert result["mechanism"] == "Oxidation"
    assert result["confidence_level"] == "high"
    assert result["factors"]["reactant_alcohol"] is True
    assert result["factors"]["oxidant_detected"] is True
    assert result["factors"]["oxidant_name"] == "PCC"
    assert result["factors"]["product_carbonyl"] is True
    assert result["user_hint"] == "Oxidation"
    assert result["hint_agreement"] is True
    assert any("Oxidant detected" in item for item in result["evidence"])
    assert "Oxidation" in result["reasoning"]


def test_unknown_mechanism_when_no_evidence():
    result = _infer_mechanism("CC", "CC", {}, None)

    assert result["mechanism"] == "unknown"
    assert result["confidence_level"] == "low"
    assert result["candidate_scores"]["SN1"]["score"] == 0
    assert result["candidate_scores"]["SN2"]["score"] == 0
    assert result["candidate_scores"]["Oxidation"]["score"] == 0
    assert result["evidence"] == []
    assert "cannot be inferred" in result["reasoning"].lower()
    assert result["inference_only"] is True
    assert result["not_validation"] is True


def test_uncertain_mechanism_when_signals_conflict():
    # Tertiary substrate with strong nucleophile + polar aprotic solvent sends
    # mixed SN1/SN2 signals; top two scores are close (<20 apart).
    result = _infer_mechanism(
        "CC(C)(C)Br",
        "CC(C)(C)O",
        {"solvent": "DMF", "reagent": "NaCN"},
        None,
    )

    assert result["mechanism"] == "uncertain"
    assert result["confidence_level"] == "low"
    assert "competing signals" in result["reasoning"].lower()
    scores = {
        name: info["score"] for name, info in result["candidate_scores"].items()
    }
    assert scores["SN1"] > 0
    assert scores["SN2"] > 0
    assert result["inference_only"] is True
    assert result["not_validation"] is True


def test_user_hint_never_overrides_structural_inference():
    result = _infer_mechanism(
        "CCBr",
        "CCC#N",
        {"reagent": "NaCN", "solvent": "DMF"},
        "SN1",
    )

    assert result["mechanism"] == "SN2"
    assert result["user_hint"] == "SN1"
    assert result["hint_agreement"] is False


def test_agent_node_returns_state_delta_without_touching_prediction_or_validation():
    state = _state(
        "CCO",
        "CC=O",
        {"oxidant": "PCC"},
        "Oxidation",
    )
    state["confidence"] = 0.77
    state["validation_results"] = {"product_validation": False}
    state["warnings"] = []
    original_prediction = state["prediction"]
    original_validation = dict(state["validation_results"])

    update = mechanism_inference_agent(state)

    assert update["status"] == "mechanism_inferred"
    assert update["current_agent"] == "mechanism_inference"
    assert update["mechanism_inference"]["mechanism"] == "Oxidation"
    assert "prediction" not in update
    assert "validation_results" not in update
    assert "confidence" not in update
    assert state["prediction"] == original_prediction
    assert state["validation_results"] == original_validation


def test_agent_node_failure_is_graceful(monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("inference exploded")

    monkeypatch.setattr(mechanism_module, "_infer_mechanism", boom)
    state = _state("CCO", "CC=O", {"oxidant": "PCC"}, "Oxidation")

    update = mechanism_inference_agent(state)

    assert update["status"] == "mechanism_inferred"
    assert update["mechanism_inference"]["mechanism"] == "unknown"
    assert update["mechanism_inference"]["confidence_level"] == "low"
    assert update["mechanism_inference"]["error"] == "RuntimeError"
    assert update["mechanism_inference"]["not_validation"] is True
    assert any(
        "Mechanism inference failed: RuntimeError" in warning
        for warning in update["warnings"]
    )
