"""Tests for the Phase 3 ProductRanker (agents/product_ranker.py).

Covers:
- Correct score calculation
- Dynamic weight redistribution when factors are unavailable
- Missing literature evidence
- Missing reaction conditions
- All factors unavailable (fallback to model order)
- Invalid candidate exclusion
- Duplicate exclusion
- Ranking order
- Deterministic repeated results
- Ranking failure fallback to validated model order
"""

from __future__ import annotations

import pytest

import agents.product_ranker as ranker


# ---------------------------------------------------------------------------
# Fixtures: synthetic candidate metadata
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


def _metadata(candidates, model_reactants="CCO", version="1.0", include_model=True):
    valid_count = 0
    for c in candidates:
        if isinstance(c, dict) and c.get("chemical_valid") and not c.get("rejected") and not c.get("is_duplicate"):
            valid_count += 1
    md = {
        "version": version,
        "model_reactants": model_reactants,
        "candidates": candidates,
        "candidate_validation": {
            "total_candidates": len(candidates),
            "valid_candidate_count": valid_count,
        },
    }
    if include_model:
        md["model"] = "ReactionT5v2-test"
    return md


def _make_state(metadata=None, conditions=None, retrieved_context=None,
                smiles="CCO", canonical_smiles="CCO", mechanism=None):
    return {
        "smiles": smiles,
        "canonical_smiles": canonical_smiles,
        "conditions": conditions if conditions is not None else {},
        "mechanism": mechanism,
        "prediction_metadata": metadata,
        "retrieved_context": retrieved_context if retrieved_context is not None else [],
    }


# ---------------------------------------------------------------------------
# Test: correct score calculation
# ---------------------------------------------------------------------------


def test_score_calculation_all_factors_available():
    """All five factors available; final score is weighted combination."""
    cands = [_candidate(1, "CC=O", -0.1), _candidate(2, "CCC=O", -0.5)]
    md = _metadata(cands, model_reactants="CCO")
    st = _make_state(
        md,
        conditions={"solvent": "DMF", "base": "K2CO3"},
        retrieved_context=[{
            "content": "CC=O product yield 85% in DMF with K2CO3",
            "metadata": {"pdf_name": "study.pdf", "page": 4},
        }],
    )

    result = ranker.rank_candidates(st)

    assert result["total_eligible"] == 2
    assert result["all_factors_unavailable"] is False
    assert result["ranking_method"] == ranker.RANKER_METHOD
    assert result["ranking_version"] == ranker.RANKER_VERSION

    top = result["candidates"][0]
    assert top["rank_position"] == 1
    assert top["model_rank"] == 1  # rank 1 gets highest model_rank score
    assert top["final_score"] is not None
    assert 0.0 <= top["final_score"] <= 100.0

    # Every factor score present.
    for factor in ranker.FACTOR_ORDER:
        assert top["factor_scores"][factor] is not None
        assert 0.0 <= top["factor_scores"][factor] <= 100.0

    # Adjusted weights sum to 1.0 when all factors available.
    w = top["adjusted_weights"]
    assert abs(sum(w.values()) - 1.0) < 1e-9
    assert w["chemical_compatibility"] == 0.25
    assert w["literature_support"] == 0.25
    assert w["reaction_conditions"] == 0.20
    assert w["reaction_plausibility"] == 0.15
    assert w["model_rank"] == 0.15

    # Audit fields present.
    assert top["ranking_explanation"]
    assert top["evidence_references"]
    assert top["ranking_method"] == ranker.RANKER_METHOD
    assert top["ranking_version"] == ranker.RANKER_VERSION
    assert top["chemical_valid"] is True
    assert top["rejected"] is False
    assert top["is_duplicate"] is False


# ---------------------------------------------------------------------------
# Test: dynamic weight redistribution
# ---------------------------------------------------------------------------


def test_weight_redistribution_missing_literature():
    """Literature unavailable; its weight redistributes to others."""
    cands = [_candidate(1, "CC=O", -0.1)]
    md = _metadata(cands, model_reactants="CCO")
    st = _make_state(
        md, conditions={"solvent": "DMF"}, retrieved_context=[]
    )

    result = ranker.rank_candidates(st)
    top = result["candidates"][0]
    w = top["adjusted_weights"]

    assert top["evidence_availability"]["literature_support"] is False
    assert w["literature_support"] == 0.0
    # Remaining weights sum to 1.0.
    assert abs(sum(w.values()) - 1.0) < 1e-9
    # Literature weight redistributed among the other 4.
    assert abs(w["chemical_compatibility"] - 0.25 / 0.75) < 1e-9
    assert abs(w["reaction_conditions"] - 0.20 / 0.75) < 1e-9
    assert abs(w["reaction_plausibility"] - 0.15 / 0.75) < 1e-9
    assert abs(w["model_rank"] - 0.15 / 0.75) < 1e-9


def test_weight_redistribution_missing_conditions():
    """Conditions unavailable; redistributed."""
    cands = [_candidate(1, "CC=O", -0.1)]
    md = _metadata(cands, model_reactants="CCO")
    st = _make_state(
        md, conditions={},
        retrieved_context=[{"content": "some reaction evidence",
                            "metadata": {"pdf_name": "a.pdf"}}]
    )

    result = ranker.rank_candidates(st)
    top = result["candidates"][0]
    w = top["adjusted_weights"]

    assert top["evidence_availability"]["reaction_conditions"] is False
    assert w["reaction_conditions"] == 0.0
    assert abs(sum(w.values()) - 1.0) < 1e-9


def test_weight_redistribution_multiple_unavailable():
    """Both literature and conditions unavailable."""
    cands = [_candidate(1, "CC=O", -0.1)]
    md = _metadata(cands, model_reactants="CCO")
    st = _make_state(md, conditions={}, retrieved_context=[])

    result = ranker.rank_candidates(st)
    top = result["candidates"][0]
    w = top["adjusted_weights"]

    assert w["literature_support"] == 0.0
    assert w["reaction_conditions"] == 0.0
    # chem (0.25) + plausibility (0.15) + model_rank (0.15) = 0.55
    remaining = 0.25 + 0.15 + 0.15
    assert abs(w["chemical_compatibility"] - 0.25 / remaining) < 1e-9
    assert abs(sum(w.values()) - 1.0) < 1e-9


# ---------------------------------------------------------------------------
# Test: all factors unavailable
# ---------------------------------------------------------------------------


def test_all_factors_unavailable_preserves_model_order():
    """No factors available: preserve model order, mark unscored."""
    cands = [
        _candidate(3, "CCC=O", -0.9),
        _candidate(1, "CC=O", -0.1),
        _candidate(2, "CC(=O)C", -0.5),
    ]
    md = _metadata(cands, model_reactants="", include_model=False)
    st = _make_state(md, conditions={}, retrieved_context=[],
                     smiles="", canonical_smiles="")

    result = ranker.rank_candidates(st)

    assert result["all_factors_unavailable"] is True
    ranks = [c["model_rank"] for c in result["candidates"]]
    assert ranks == [1, 2, 3], "original model order (by model_rank) preserved"

    for c in result["candidates"]:
        assert c["final_score"] is None
        assert c["ranking_explanation"].startswith("No ranking factors")


# ---------------------------------------------------------------------------
# Test: invalid candidate exclusion
# ---------------------------------------------------------------------------


def test_invalid_candidates_excluded():
    """Invalid candidates never enter ranking."""
    cands = [
        _candidate(1, "not_a_smiles", -0.1, valid=False),
        _candidate(2, "CC=O", -0.5, valid=True),
    ]
    md = _metadata(cands, model_reactants="CCO")
    st = _make_state(
        md,
        conditions={"solvent": "DMF"},
        retrieved_context=[{"content": "CC=O evidence",
                            "metadata": {"pdf_name": "a.pdf"}}],
    )

    result = ranker.rank_candidates(st)

    assert result["total_eligible"] == 1
    assert result["candidates"][0]["model_rank"] == 2
    assert result["excluded_candidates"][0]["model_rank"] == 1
    assert result["excluded_candidates"][0]["chemical_valid"] is False
    assert result["excluded_candidates"][0]["rejected"] is True


def test_invalid_candidate_never_ranked_above_valid():
    """Even with best model rank, invalid candidate is excluded."""
    cands = [
        _candidate(1, "bad_smiles", -0.01, valid=False),
        _candidate(5, "CC=O", -0.9, valid=True),
    ]
    md = _metadata(cands, model_reactants="CCO")
    st = _make_state(
        md,
        conditions={"solvent": "DMF"},
        retrieved_context=[{"content": "evidence",
                            "metadata": {"pdf_name": "a.pdf"}}],
    )

    result = ranker.rank_candidates(st)
    assert result["candidates"][0]["model_rank"] == 5
    assert result["candidates"][0]["rank_position"] == 1


# ---------------------------------------------------------------------------
# Test: duplicate exclusion
# ---------------------------------------------------------------------------


def test_duplicate_candidates_no_separate_position():
    """Duplicate canonical SMILES does not get its own rank position."""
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

    result = ranker.rank_candidates(st)

    # Only 2 eligible (rank 1 and rank 3); rank 2 excluded as duplicate.
    assert result["total_eligible"] == 2
    eligible_ranks = [c["model_rank"] for c in result["candidates"]]
    assert eligible_ranks == [1, 3]

    dup_excluded = [e for e in result["excluded_candidates"]
                    if e.get("is_duplicate")]
    assert len(dup_excluded) == 1
    assert dup_excluded[0]["model_rank"] == 2
    assert dup_excluded[0]["duplicate_of_rank"] == 1


# ---------------------------------------------------------------------------
# Test: ranking order
# ---------------------------------------------------------------------------


def test_ranking_order_by_final_score():
    """Candidates sorted by final score descending."""
    cands = [
        _candidate(1, "CC=O", -0.1),
        _candidate(2, "CCC=O", -0.5),
        _candidate(3, "CCCC=O", -0.9),
    ]
    md = _metadata(cands, model_reactants="CCO")
    st = _make_state(
        md,
        conditions={"solvent": "DMF", "base": "NaH"},
        retrieved_context=[{"content": "CCCC=O product",
                            "metadata": {"pdf_name": "a.pdf"}}],
    )

    result = ranker.rank_candidates(st)
    scores = [c["final_score"] for c in result["candidates"]]
    assert scores == sorted(scores, reverse=True)
    positions = [c["rank_position"] for c in result["candidates"]]
    assert positions == [1, 2, 3]


# ---------------------------------------------------------------------------
# Test: deterministic repeated results
# ---------------------------------------------------------------------------


def test_deterministic_repeated_results():
    """Same input produces identical ranking twice."""
    cands = [
        _candidate(1, "CC=O", -0.1),
        _candidate(2, "CCC=O", -0.5),
    ]
    md = _metadata(cands, model_reactants="CCO")
    st = _make_state(
        md,
        conditions={"solvent": "DMF"},
        retrieved_context=[{"content": "evidence",
                            "metadata": {"pdf_name": "a.pdf"}}],
    )

    first = ranker.rank_candidates(dict(st))
    second = ranker.rank_candidates(dict(st))

    assert first == second


# ---------------------------------------------------------------------------
# Test: fallback to validated model order
# ---------------------------------------------------------------------------


def test_fallback_to_model_order_when_unscored():
    """When all factors unavailable, fallback to model rank order."""
    cands = [
        _candidate(5, "CCCC=O", -0.9),
        _candidate(1, "CC=O", -0.1),
        _candidate(3, "CC(=O)C", -0.5),
    ]
    md = _metadata(cands, model_reactants="", include_model=False)
    st = _make_state(md, conditions={}, retrieved_context=[],
                     smiles="", canonical_smiles="")

    result = ranker.rank_candidates(st)

    assert result["all_factors_unavailable"] is True
    ranks = [c["model_rank"] for c in result["candidates"]]
    assert ranks == [1, 3, 5]  # original model order (by model_rank) preserved

    for c in result["candidates"]:
        assert c["final_score"] is None
        assert c["ranking_explanation"].startswith("No ranking factors")


def test_empty_candidate_list():
    """No candidates: empty ranking, no error."""
    md = _metadata([], model_reactants="CCO")
    st = _make_state(
        md,
        conditions={"solvent": "DMF"},
        retrieved_context=[{"content": "evidence",
                            "metadata": {"pdf_name": "a.pdf"}}],
    )

    result = ranker.rank_candidates(st)
    assert result["candidates"] == []
    assert result["excluded_candidates"] == []
    assert result["total_eligible"] == 0
    assert result["total_excluded"] == 0


def test_missing_metadata():
    """Missing prediction_metadata: graceful empty result."""
    st = _make_state(metadata=None, conditions={"solvent": "DMF"},
                     retrieved_context=[{"content": "evidence",
                                         "metadata": {"pdf_name": "a.pdf"}}])

    result = ranker.rank_candidates(st)
    assert result["candidates"] == []
    assert result["total_eligible"] == 0


def test_malformed_candidate_excluded():
    """Non-dict candidate excluded without error."""
    cands = [
        {"model_rank": 1, "smiles": "CC=O", "chemical_valid": True, "rejected": False, "is_duplicate": False},
        "not_a_dict", None
    ]
    md = _metadata(cands, model_reactants="CCO")
    st = _make_state(
        md,
        conditions={"solvent": "DMF"},
        retrieved_context=[{"content": "evidence",
                            "metadata": {"pdf_name": "a.pdf"}}],
    )

    result = ranker.rank_candidates(st)
    assert result["total_eligible"] == 1
    assert result["candidates"][0]["model_rank"] == 1
    assert len(result["excluded_candidates"]) == 2


# ---------------------------------------------------------------------------
# Test: auditability fields on every ranked candidate
# ---------------------------------------------------------------------------


def test_audit_fields_present():
    """Every ranked candidate carries complete audit trace."""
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

    result = ranker.rank_candidates(st)
    top = result["candidates"][0]

    assert top["model_rank"] == 1
    assert top["smiles"] == "CC=O"
    assert top["model_score"] == -0.1
    assert top["canonical_smiles"] == "CC=O"
    assert set(top["factor_scores"].keys()) == set(ranker.FACTOR_ORDER)
    assert set(top["evidence_availability"].keys()) == set(ranker.FACTOR_ORDER)
    assert set(top["adjusted_weights"].keys()) == set(ranker.FACTOR_ORDER)
    assert isinstance(top["final_score"], (int, float))
    assert isinstance(top["evidence_references"], list)
    assert top["evidence_references"][0]["source"] == "study.pdf"
    assert top["ranking_explanation"]
    assert top["ranking_method"] == ranker.RANKER_METHOD
    assert top["ranking_version"] == ranker.RANKER_VERSION
    assert top["rank_position"] == 1


def test_preserves_raw_model_score_not_confidence():
    """Raw model score preserved; not treated as confidence."""
    cands = [_candidate(1, "CC=O", -0.12345)]
    md = _metadata(cands, model_reactants="CCO")
    st = _make_state(
        md,
        conditions={"solvent": "DMF"},
        retrieved_context=[{"content": "evidence",
                            "metadata": {"pdf_name": "a.pdf"}}],
    )

    result = ranker.rank_candidates(st)
    assert result["candidates"][0]["model_score"] == -0.12345
