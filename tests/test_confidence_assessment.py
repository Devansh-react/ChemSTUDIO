"""Tests for non-probabilistic confidence and uncertainty assessment.

Verifies separated signals (verification, ProductRanker score, raw model beam
score, structural validity), ordinal confidence levels, uncertainty
indicators, and that no calibrated probability is produced.
"""

from __future__ import annotations

import pytest

import agents.confidence_assessment as confidence_module
from agents.confidence_assessment import assess_confidence, confidence_assessment_agent
from graph.state import create_prediction_state


def _ranking(
    *,
    rank1_score: float | None = 80.0,
    rank2_score: float | None = 60.0,
    all_factors_unavailable: bool = False,
):
    candidates = [{"rank_position": 1, "final_score": rank1_score}]
    if rank2_score is not None:
        candidates.append({"rank_position": 2, "final_score": rank2_score})
    return {
        "candidates": candidates,
        "all_factors_unavailable": all_factors_unavailable,
    }


def _state(
    *,
    prediction: str = "CC=O",
    verification_status: str | None = "verified",
    product_ranking: dict | None = None,
    prediction_metadata: dict | None = None,
    selected_candidate: dict | None = None,
    selection_metadata: dict | None = None,
    validation_results: dict | None = None,
    mechanism_inference: dict | None = None,
):
    state = create_prediction_state("CCO", {"oxidant": "PCC"}, "Oxidation")
    state["canonical_smiles"] = "CCO"
    state["prediction"] = prediction
    state["verification_status"] = verification_status
    state["product_ranking"] = product_ranking
    state["prediction_metadata"] = prediction_metadata
    state["selected_candidate"] = selected_candidate
    state["selection_metadata"] = selection_metadata
    state["validation_results"] = validation_results or {
        "product_validation": verification_status == "verified",
        "smiles_validation": True,
    }
    state["validation_scores"] = {}
    state["mechanism_inference"] = mechanism_inference
    state["confidence"] = 0.92
    return state


def test_verified_strong_signals_yield_high_confidence_with_separated_signals():
    state = _state(
        product_ranking=_ranking(rank1_score=90.0, rank2_score=60.0),
        selected_candidate={
            "smiles": "CC=O",
            "final_score": 90.0,
            "model_score": -0.01,
        },
        prediction_metadata={
            "candidates": [
                {"model_rank": 1, "model_score": -0.01, "smiles": "CC=O"}
            ],
            "selected_model_rank": 1,
        },
        mechanism_inference={
            "mechanism": "Oxidation",
            "confidence_level": "high",
        },
    )

    result = assess_confidence(state)

    assert result["confidence_level"] == "high"
    assert result["not_a_probability"] is True
    assert result["calibrated_probability"] is None
    assert result["signal_scores"]["verification"] == 100.0
    assert result["signal_scores"]["product_ranker"] == 90.0
    assert result["signal_scores"]["model_beam"] == 99.0
    assert result["signal_scores"]["structural_validity"] == 100.0
    assert result["weights"] == {
        "verification": 40,
        "product_ranker": 25,
        "model_beam": 20,
        "structural_validity": 15,
    }
    assert sum(result["weights"].values()) == 100
    expected_raw = 40 * 1.0 + 25 * 0.90 + 20 * 0.99 + 15 * 1.0
    assert result["raw_index"] == pytest.approx(expected_raw, abs=0.02)
    assert result["ranker_source"] == "selected_candidate"
    assert result["model_source"] == "selected_candidate"
    assert result["uncertainty_indicators"] == []
    assert 0 <= result["raw_index"] <= 100


def test_unverified_prediction_cannot_be_high_or_medium():
    state = _state(
        verification_status="unverified",
        product_ranking=_ranking(rank1_score=95.0, rank2_score=50.0),
        selected_candidate={
            "smiles": "CC=O",
            "final_score": 95.0,
            "model_score": 0.0,
        },
        prediction_metadata={
            "candidates": [{"model_rank": 1, "model_score": 0.0}],
        },
        selection_metadata={"fallback_used": True},
        validation_results={
            "product_validation": False,
            "smiles_validation": False,
        },
        mechanism_inference={"mechanism": "Oxidation", "confidence_level": "high"},
    )

    result = assess_confidence(state)

    assert result["confidence_level"] == "low"
    assert result["signal_scores"]["verification"] == 0.0
    assert result["signal_scores"]["product_ranker"] == 95.0
    # Prediction SMILES "CC=O" is structurally valid even though the reaction
    # was not verified: structural validity is not reaction correctness.
    assert result["signal_scores"]["structural_validity"] == 100.0
    assert "prediction_not_verified" in result["uncertainty_indicators"]
    assert "ranker_fallback_used" in result["uncertainty_indicators"]
    assert result["raw_index"] <= 69.0


def test_structural_validity_is_independent_from_reaction_correctness():
    # Structurally invalid prediction, even if a caller wrongly marks it valid.
    invalid = assess_confidence(
        _state(
            prediction="not-a-valid-smiles",
            verification_status="verified",
            validation_results={
                "product_validation": True,
                "smiles_validation": True,
            },
        )
    )
    assert invalid["signal_scores"]["structural_validity"] == 0.0
    assert (
        "structural_validation_failed"
        in invalid["uncertainty_indicators"]
    )
    # Verified + structural fail still cannot be high because structural
    # signal contributes 0 and raw index (40+15=55) is medium at best.
    assert invalid["confidence_level"] in {"medium", "low"}

    # Valid prediction, but unverified reaction correctness.
    valid_unverified = assess_confidence(
        _state(
            prediction="CC=O",
            verification_status="unverified",
            validation_results={
                "product_validation": False,
                "smiles_validation": False,
            },
        )
    )
    assert valid_unverified["signal_scores"]["structural_validity"] == 100.0
    assert valid_unverified["signal_scores"]["verification"] == 0.0
    assert valid_unverified["confidence_level"] == "low"


def test_narrow_candidate_score_spread_demotes_confidence():
    state = _state(
        product_ranking=_ranking(rank1_score=90.0, rank2_score=88.0),
        selected_candidate={
            "smiles": "CC=O",
            "final_score": 90.0,
            "model_score": -0.01,
        },
        prediction_metadata={
            "candidates": [{"model_rank": 1, "model_score": -0.01}],
        },
        mechanism_inference={
            "mechanism": "Oxidation",
            "confidence_level": "high",
        },
    )

    result = assess_confidence(state)

    assert result["raw_index"] >= 70.0
    assert result["score_spread"] == pytest.approx(2.0)
    assert result["score_spread_indicator"] == "narrow_score_spread"
    assert "narrow_candidate_score_spread" in result["uncertainty_indicators"]
    assert result["confidence_level"] == "medium"


def test_unknown_or_uncertain_mechanism_caps_confidence():
    base = dict(
        product_ranking=_ranking(rank1_score=95.0, rank2_score=50.0),
        selected_candidate={
            "smiles": "CC=O",
            "final_score": 95.0,
            "model_score": -0.01,
        },
        prediction_metadata={
            "candidates": [{"model_rank": 1, "model_score": -0.01}],
        },
    )

    unknown = assess_confidence(
        _state(
            **base,
            mechanism_inference={
                "mechanism": "unknown",
                "confidence_level": "low",
            },
        )
    )
    assert unknown["confidence_level"] != "high"
    assert unknown["confidence_level"] in {"medium", "low"}
    assert "mechanism_uncertain_or_unknown" in unknown["uncertainty_indicators"]

    uncertain = assess_confidence(
        _state(
            **base,
            mechanism_inference={
                "mechanism": "uncertain",
                "confidence_level": "low",
            },
        )
    )
    assert uncertain["confidence_level"] in {"medium", "low"}
    assert "mechanism_uncertain_or_unknown" in uncertain["uncertainty_indicators"]


def test_missing_verification_status_is_uncertain():
    result = assess_confidence(_state(verification_status=None))

    assert result["confidence_level"] == "uncertain"
    assert "verification_status_missing" in result["uncertainty_indicators"]
    assert result["not_a_probability"] is True
    assert result["calibrated_probability"] is None


def test_ranker_factors_unavailable_zeroes_ranker_signal():
    result = assess_confidence(
        _state(
            product_ranking=_ranking(
                rank1_score=95.0,
                rank2_score=50.0,
                all_factors_unavailable=True,
            ),
            selected_candidate={
                "smiles": "CC=O",
                "final_score": 95.0,
                "model_score": 0.0,
            },
            prediction_metadata={
                "candidates": [{"model_rank": 1, "model_score": 0.0}],
            },
        )
    )

    assert result["signal_scores"]["product_ranker"] == 0.0
    assert "ranker_factors_unavailable" in result["uncertainty_indicators"]


def test_agent_node_returns_ordinal_level_without_overwriting_numeric_confidence():
    state = _state(
        product_ranking=_ranking(rank1_score=90.0, rank2_score=60.0),
        selected_candidate={
            "smiles": "CC=O",
            "final_score": 90.0,
            "model_score": -0.01,
        },
        prediction_metadata={
            "candidates": [{"model_rank": 1, "model_score": -0.01}],
        },
        mechanism_inference={
            "mechanism": "Oxidation",
            "confidence_level": "high",
        },
    )
    legacy_confidence = state["confidence"]

    update = confidence_assessment_agent(state)

    assert update["status"] == "confidence_assessed"
    assert update["current_agent"] == "confidence_assessment"
    assert update["confidence_level"] == "high"
    assert update["confidence_assessment"]["confidence_level"] == "high"
    # The legacy numeric field is not overwritten with a string.
    assert "confidence" not in update
    assert state["confidence"] == legacy_confidence


def test_agent_node_failure_is_graceful(monkeypatch):
    def boom(*args, **kwargs):
        raise ValueError("assessment exploded")

    monkeypatch.setattr(confidence_module, "assess_confidence", boom)
    state = _state()

    update = confidence_assessment_agent(state)

    assert update["status"] == "confidence_assessed"
    assert update["confidence_level"] == "uncertain"
    assert update["confidence_assessment"]["confidence_level"] == "uncertain"
    assert update["confidence_assessment"]["calibrated_probability"] is None
    assert update["confidence_assessment"]["not_a_probability"] is True
    assert "confidence" not in update
    assert any(
        "Confidence assessment failed: ValueError" in warning
        for warning in update["warnings"]
    )
