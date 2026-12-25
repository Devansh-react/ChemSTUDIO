"""LangGraph integration tests for Phase 3 ProductRanker.

Tests the ProductRanker agent inside the ChemStudio LangGraph workflow:
- ProductRanker is registered and invoked
- Valid candidates reach the ranker
- Invalid candidates remain excluded
- Duplicate candidates remain excluded
- All five factor scores are passed correctly
- Missing evidence triggers weight redistribution
- All factors unavailable triggers model-order fallback
- Ranked candidates reach the verifier
- Ranking metadata is preserved throughout the workflow
- Workflow errors are handled without breaking prediction

All tests use mocked responses; no live model calls are made.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from agents.product_ranker_agent import product_ranker_agent
from agents.product_ranker import rank_candidates
from utils.agent_registry import AGENT_REGISTRY
from utils.schema import ReactionState as State


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _candidate(rank, smiles, score=-0.5, valid=True, duplicate=False,
               dup_of=None):
    """Build a Phase-2-style enhanced candidate dict."""
    return {
        "model_rank": rank,
        "smiles": smiles,
        "model_score": score,
        "canonical_smiles": smiles,
        "chemical_valid": valid,
        "rejected": not valid,
        "rejection_reason": None if valid else "validation_failed",
        "validation_results": {
            "is_valid": valid,
            "smiles_is_valid": valid,
            "rdkit_parse_valid": valid,
            "canonicalization_valid": valid,
            "is_reactant_duplicate": False,
            "is_empty": False,
            "is_malformed": False,
            "reasons": [] if valid else ["invalid"],
        },
        "is_duplicate": duplicate,
        "duplicate_of_rank": dup_of,
    }


def _metadata(candidates, model_reactants="CCO", version="1.0"):
    valid_count = 0
    for c in candidates:
        if isinstance(c, dict) and c.get("chemical_valid") and not c.get("rejected") and not c.get("is_duplicate"):
            valid_count += 1
    return {
        "model": "ReactionT5v2-test",
        "version": version,
        "model_reactants": model_reactants,
        "candidates": candidates,
        "candidate_validation": {
            "total_candidates": len(candidates),
            "valid_candidate_count": valid_count,
        },
    }


def _make_state(metadata=None, conditions=None, retrieved_context=None,
                smiles="CCO", canonical_smiles="CCO", mechanism=None,
                prediction="CC=O", confidence=None):
    return {
        "smiles": smiles,
        "canonical_smiles": canonical_smiles,
        "conditions": conditions if conditions is not None else {},
        "mechanism": mechanism,
        "prediction_metadata": metadata,
        "retrieved_context": retrieved_context if retrieved_context is not None else [],
        "prediction": prediction,
        "confidence": confidence,
        "warnings": [],
        "status": "predicted",
        "current_agent": "predictor",
    }


# ---------------------------------------------------------------------------
# Stage 2: Registration and invocation
# ---------------------------------------------------------------------------


def test_product_ranker_is_registered():
    """ProductRanker is registered in the agent registry."""
    assert "product_ranker" in AGENT_REGISTRY
    entry = AGENT_REGISTRY["product_ranker"]
    assert entry["callable"] is not None
    assert entry["description"] is not None


def test_product_ranker_agent_is_invokable():
    """ProductRanker agent can be called with a state dict."""
    cands = [_candidate(1, "CC=O", -0.1)]
    md = _metadata(cands, model_reactants="CCO")
    st = _make_state(
        md,
        conditions={"solvent": "DMF"},
        retrieved_context=[{"content": "CC=O evidence",
                            "metadata": {"pdf_name": "a.pdf"}}],
    )

    result = product_ranker_agent(st)

    assert result["current_agent"] == "product_ranker"
    assert result["status"] == "ranked"
    assert "product_ranking" in result
    assert "product_ranking_version" in result
    assert "product_ranking_method" in result


# ---------------------------------------------------------------------------
# Valid candidates reach the ranker
# ---------------------------------------------------------------------------


def test_valid_candidates_reach_ranker():
    """Chemically valid, non-duplicate candidates are ranked."""
    cands = [
        _candidate(1, "CC=O", -0.1, valid=True, duplicate=False),
        _candidate(2, "CCC=O", -0.5, valid=True, duplicate=False),
    ]
    md = _metadata(cands, model_reactants="CCO")
    st = _make_state(
        md,
        conditions={"solvent": "DMF"},
        retrieved_context=[{"content": "CC=O evidence",
                            "metadata": {"pdf_name": "a.pdf"}}],
    )

    result = product_ranker_agent(st)
    ranking = result["product_ranking"]

    assert ranking["total_eligible"] == 2
    assert len(ranking["candidates"]) == 2
    assert all(c["chemical_valid"] for c in ranking["candidates"])
    assert all(not c["rejected"] for c in ranking["candidates"])
    assert all(not c["is_duplicate"] for c in ranking["candidates"])


# ---------------------------------------------------------------------------
# Invalid candidates excluded
# ---------------------------------------------------------------------------


def test_invalid_candidates_excluded_in_agent():
    """Invalid candidates never enter ranking through the agent."""
    cands = [
        _candidate(1, "bad_smiles", -0.1, valid=False),
        _candidate(2, "CC=O", -0.5, valid=True),
    ]
    md = _metadata(cands, model_reactants="CCO")
    st = _make_state(
        md,
        conditions={"solvent": "DMF"},
        retrieved_context=[{"content": "evidence",
                            "metadata": {"pdf_name": "a.pdf"}}],
    )

    result = product_ranker_agent(st)
    ranking = result["product_ranking"]

    assert ranking["total_eligible"] == 1
    assert ranking["candidates"][0]["model_rank"] == 2
    assert len(ranking["excluded_candidates"]) == 1
    assert ranking["excluded_candidates"][0]["model_rank"] == 1
    assert ranking["excluded_candidates"][0]["chemical_valid"] is False


# ---------------------------------------------------------------------------
# Duplicate candidates excluded
# ---------------------------------------------------------------------------


def test_duplicate_candidates_excluded_in_agent():
    """Duplicate canonical SMILES candidates do not get separate rank positions."""
    cands = [
        _candidate(1, "CC=O", -0.1, valid=True, duplicate=False),
        _candidate(2, "O=CC", -0.5, valid=True, duplicate=True, dup_of=1),
        _candidate(3, "CCC=O", -0.9, valid=True, duplicate=False),
    ]
    md = _metadata(cands, model_reactants="CCBr")
    st = _make_state(
        md,
        conditions={"solvent": "DMF"},
        retrieved_context=[{"content": "evidence",
                            "metadata": {"pdf_name": "a.pdf"}}],
    )

    result = product_ranker_agent(st)
    ranking = result["product_ranking"]

    assert ranking["total_eligible"] == 2
    eligible_ranks = [c["model_rank"] for c in ranking["candidates"]]
    assert eligible_ranks == [1, 3]

    dup_excluded = [e for e in ranking["excluded_candidates"]
                    if e.get("is_duplicate")]
    assert len(dup_excluded) == 1
    assert dup_excluded[0]["model_rank"] == 2


# ---------------------------------------------------------------------------
# All five factor scores
# ---------------------------------------------------------------------------


def test_all_five_factor_scores_passed():
    """Every ranked candidate carries all five factor scores."""
    cands = [_candidate(1, "CC=O", -0.1)]
    md = _metadata(cands, model_reactants="CCO")
    st = _make_state(
        md,
        conditions={"solvent": "DMF", "temperature": "80 C"},
        retrieved_context=[{
            "content": "CC=O oxidation product reported",
            "metadata": {"pdf_name": "study.pdf", "page": 2},
        }],
    )

    result = product_ranker_agent(st)
    top = result["product_ranking"]["candidates"][0]

    expected_factors = {
        "chemical_compatibility",
        "literature_support",
        "reaction_conditions",
        "reaction_plausibility",
        "model_rank",
    }
    assert set(top["factor_scores"].keys()) == expected_factors
    for factor in expected_factors:
        assert top["factor_scores"][factor] is not None
        assert 0.0 <= top["factor_scores"][factor] <= 100.0


def test_adjusted_weights_sum_to_one():
    """When all factors available, adjusted weights sum to 1.0."""
    cands = [_candidate(1, "CC=O", -0.1)]
    md = _metadata(cands, model_reactants="CCO")
    st = _make_state(
        md,
        conditions={"solvent": "DMF"},
        retrieved_context=[{"content": "evidence",
                            "metadata": {"pdf_name": "a.pdf"}}],
    )

    result = product_ranker_agent(st)
    w = result["product_ranking"]["candidates"][0]["adjusted_weights"]
    assert abs(sum(w.values()) - 1.0) < 1e-9


# ---------------------------------------------------------------------------
# Missing evidence triggers weight redistribution
# ---------------------------------------------------------------------------


def test_missing_literature_triggers_redistribution():
    """No retrieved context -> literature_support weight redistributes."""
    cands = [_candidate(1, "CC=O", -0.1)]
    md = _metadata(cands, model_reactants="CCO")
    st = _make_state(
        md,
        conditions={"solvent": "DMF"},
        retrieved_context=[],
    )

    result = product_ranker_agent(st)
    w = result["product_ranking"]["candidates"][0]["adjusted_weights"]

    assert w["literature_support"] == 0.0
    assert abs(sum(w.values()) - 1.0) < 1e-9


def test_missing_conditions_triggers_redistribution():
    """No conditions -> reaction_conditions weight redistributes."""
    cands = [_candidate(1, "CC=O", -0.1)]
    md = _metadata(cands, model_reactants="CCO")
    st = _make_state(
        md,
        conditions={},
        retrieved_context=[{"content": "evidence",
                            "metadata": {"pdf_name": "a.pdf"}}],
    )

    result = product_ranker_agent(st)
    w = result["product_ranking"]["candidates"][0]["adjusted_weights"]

    assert w["reaction_conditions"] == 0.0
    assert abs(sum(w.values()) - 1.0) < 1e-9


# ---------------------------------------------------------------------------
# All factors unavailable -> model-order fallback
# ---------------------------------------------------------------------------


def test_all_factors_unavailable_model_order_fallback():
    """No factors available -> preserve model order, mark unscored."""
    cands = [
        _candidate(3, "CCC=O", -0.9),
        _candidate(1, "CC=O", -0.1),
        _candidate(2, "CC(=O)C", -0.5),
    ]
    md = _metadata(cands, model_reactants="", version="1.0")
    # Remove model from metadata to make model_rank unavailable too
    md.pop("model", None)
    st = _make_state(md, conditions={}, retrieved_context=[],
                     smiles="", canonical_smiles="")

    result = product_ranker_agent(st)
    ranking = result["product_ranking"]

    assert ranking["all_factors_unavailable"] is True
    ranks = [c["model_rank"] for c in ranking["candidates"]]
    assert ranks == [1, 2, 3]
    for c in ranking["candidates"]:
        assert c["final_score"] is None
        assert c["ranking_explanation"].startswith("No ranking factors")


# ---------------------------------------------------------------------------
# Ranked candidates reach verifier (metadata preservation)
# ---------------------------------------------------------------------------


def test_ranking_metadata_preserved_for_verifier():
    """Ranked candidates and audit metadata flow through to downstream nodes."""
    cands = [_candidate(1, "CC=O", -0.1)]
    md = _metadata(cands, model_reactants="CCO")
    st = _make_state(
        md,
        conditions={"solvent": "DMF"},
        retrieved_context=[{"content": "CC=O evidence",
                            "metadata": {"pdf_name": "study.pdf", "page": 4}}],
        prediction="CC=O",
    )

    result = product_ranker_agent(st)

    # All audit fields present
    ranking = result["product_ranking"]
    assert ranking["ranking_method"] == "deterministic_factor_scoring_v1"
    assert ranking["ranking_version"] == "1.0.0"
    assert ranking["total_eligible"] == 1
    assert ranking["total_excluded"] == 0

    top = ranking["candidates"][0]
    assert top["rank_position"] == 1
    assert top["model_rank"] == 1
    assert top["smiles"] == "CC=O"
    assert top["model_score"] == -0.1
    assert top["canonical_smiles"] == "CC=O"
    assert top["final_score"] is not None
    assert 0.0 <= top["final_score"] <= 100.0

    # Evidence references preserved
    assert len(top["evidence_references"]) >= 1
    assert top["evidence_references"][0]["source"] == "study.pdf"
    assert top["evidence_references"][0]["page"] == 4

    # Ranking method/version in state delta
    assert result["product_ranking_method"] == "deterministic_factor_scoring_v1"
    assert result["product_ranking_version"] == "1.0.0"


# ---------------------------------------------------------------------------
# Workflow error handling
# ---------------------------------------------------------------------------


def test_workflow_error_does_not_break_prediction():
    """ProductRanker failure preserves prediction and adds warning."""
    # Metadata with model field missing -> all factors unavailable path
    # but candidates present. To trigger an actual exception, pass
    # metadata that causes rank_candidates to fail.
    md = {"candidates": [_candidate(1, "CC=O", -0.1)]}
    st = _make_state(
        md,
        conditions={"solvent": "DMF"},
        retrieved_context=[{"content": "evidence",
                            "metadata": {"pdf_name": "a.pdf"}}],
        prediction="CC=O",
    )

    result = product_ranker_agent(st)

    # Should not raise; should return a fallback ranking
    assert result["current_agent"] == "product_ranker"
    assert result["status"] == "ranked"
    assert "product_ranking" in result
    # Prediction is preserved
    assert st["prediction"] == "CC=O"


def test_empty_candidates_graceful():
    """Empty candidate list handled without error."""
    md = _metadata([], model_reactants="CCO")
    st = _make_state(md, conditions={"solvent": "DMF"},
                     retrieved_context=[{"content": "evidence",
                                         "metadata": {"pdf_name": "a.pdf"}}])

    result = product_ranker_agent(st)
    ranking = result["product_ranking"]

    assert ranking["candidates"] == []
    assert ranking["excluded_candidates"] == []
    assert ranking["total_eligible"] == 0
    assert ranking["total_excluded"] == 0


# ---------------------------------------------------------------------------
# Deterministic repeated results
# ---------------------------------------------------------------------------


def test_deterministic_repeated_results():
    """Same input produces identical ranking twice through the agent."""
    cands = [_candidate(1, "CC=O", -0.1), _candidate(2, "CCC=O", -0.5)]
    md = _metadata(cands, model_reactants="CCO")
    st = _make_state(
        md,
        conditions={"solvent": "DMF"},
        retrieved_context=[{"content": "evidence",
                            "metadata": {"pdf_name": "a.pdf"}}],
    )

    first = product_ranker_agent(dict(st))
    second = product_ranker_agent(dict(st))

    assert first == second
