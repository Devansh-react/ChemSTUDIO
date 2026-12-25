"""LangGraph agent wrapper for the Phase 3 ProductRanker.

Wraps ``agents.product_ranker.rank_candidates`` as a LangGraph-compatible
agent node: it reads workflow state, runs deterministic candidate ranking,
and returns a state delta that the supervisor merges into the workflow.

The agent is positioned after the predictor (Phase 2 candidate validation)
and before the verifier, so ranked candidates and their audit metadata are
available to downstream nodes.
"""

from __future__ import annotations

from typing import Any

from agents.product_ranker import rank_candidates
from utils.schema import ReactionState as State


def product_ranker_agent(state: State) -> dict[str, Any]:
    """Rank chemically valid, non-duplicate product candidates.

    Reads:
        - ``state["prediction_metadata"]`` — Phase 2 candidate metadata
          (candidates, validation results, selected candidate, etc.)
        - ``state["retrieved_context"]`` — literature evidence from RAG
        - ``state["conditions"]`` — reaction conditions
        - ``state["mechanism"]`` — reaction mechanism (advisory only)
        - ``state["canonical_smiles"]`` / ``state["smiles"]`` — reactants

    Returns a state delta with:
        - ``product_ranking`` — full ranking result
        - ``product_ranking_version`` — ranker version
        - ``product_ranking_method`` — ranking method identifier
        - ``current_agent`` — set to ``"product_ranker"``
        - ``status`` — set to ``"ranked"``
        - ``warnings`` — appended warning on failure (never breaks prediction)
    """
    metadata = state.get("prediction_metadata") or {}

    # Guard: no candidates to rank -> preserve state, mark as ranked.
    candidates = metadata.get("candidates") if isinstance(metadata, dict) else None
    if not isinstance(candidates, list) or len(candidates) == 0:
        return {
            "product_ranking": {
                "candidates": [],
                "excluded_candidates": [],
                "all_factors_unavailable": True,
                "ranking_method": "deterministic_factor_scoring_v1",
                "ranking_version": "1.0.0",
                "base_weights": {
                    "chemical_compatibility": 0.25,
                    "literature_support": 0.25,
                    "reaction_conditions": 0.20,
                    "reaction_plausibility": 0.15,
                    "model_rank": 0.15,
                },
                "adjusted_weights": {},
                "factor_availability": {},
                "total_eligible": 0,
                "total_excluded": 0,
            },
            "product_ranking_version": "1.0.0",
            "product_ranking_method": "deterministic_factor_scoring_v1",
            "current_agent": "product_ranker",
            "status": "ranked",
        }

    try:
        result = rank_candidates(state)
    except Exception as error:  # pragma: no cover - defensive boundary
        # Never break the prediction workflow. Record the failure and
        # preserve the original candidate order as a fallback.
        warnings = list(state.get("warnings", []))
        warning = f"ProductRanker failed: {type(error).__name__}"
        if warning not in warnings:
            warnings.append(warning)

        # Build a minimal fallback that preserves model order for eligible
        # candidates (valid, non-duplicate) without scoring.
        eligible = []
        excluded = []
        for cand in candidates:
            if not isinstance(cand, dict):
                excluded.append({
                    "model_rank": None,
                    "smiles": None,
                    "model_score": None,
                    "canonical_smiles": None,
                    "reason": "non_object_candidate",
                    "chemical_valid": False,
                    "rejected": True,
                    "is_duplicate": False,
                })
                continue
            if not cand.get("chemical_valid") or cand.get("rejected"):
                excluded.append({
                    "model_rank": cand.get("model_rank"),
                    "smiles": cand.get("smiles"),
                    "model_score": cand.get("model_score"),
                    "canonical_smiles": cand.get("canonical_smiles"),
                    "reason": cand.get("rejection_reason") or "validation_failed",
                    "chemical_valid": cand.get("chemical_valid", False),
                    "rejected": cand.get("rejected", True),
                    "is_duplicate": cand.get("is_duplicate", False),
                })
                continue
            if cand.get("is_duplicate"):
                excluded.append({
                    "model_rank": cand.get("model_rank"),
                    "smiles": cand.get("smiles"),
                    "model_score": cand.get("model_score"),
                    "canonical_smiles": cand.get("canonical_smiles"),
                    "reason": f"duplicate_of_rank_{cand.get('duplicate_of_rank')}",
                    "chemical_valid": True,
                    "rejected": False,
                    "is_duplicate": True,
                    "duplicate_of_rank": cand.get("duplicate_of_rank"),
                })
                continue
            eligible.append(cand)

        eligible.sort(key=lambda c: c.get("model_rank") or 0)
        for position, cand in enumerate(eligible, start=1):
            cand["rank_position"] = position
            cand["final_score"] = None
            cand["ranking_explanation"] = (
                "ProductRanker failed; preserved original model order."
            )

        return {
            "product_ranking": {
                "candidates": eligible,
                "excluded_candidates": excluded,
                "all_factors_unavailable": True,
                "ranking_method": "deterministic_factor_scoring_v1",
                "ranking_version": "1.0.0",
                "base_weights": {
                    "chemical_compatibility": 0.25,
                    "literature_support": 0.25,
                    "reaction_conditions": 0.20,
                    "reaction_plausibility": 0.15,
                    "model_rank": 0.15,
                },
                "adjusted_weights": {},
                "factor_availability": {},
                "total_eligible": len(eligible),
                "total_excluded": len(excluded),
            },
            "product_ranking_version": "1.0.0",
            "product_ranking_method": "deterministic_factor_scoring_v1",
            "current_agent": "product_ranker",
            "status": "ranked",
            "warnings": warnings,
        }

    return {
        "product_ranking": result,
        "product_ranking_version": result.get("ranking_version", "1.0.0"),
        "product_ranking_method": result.get("ranking_method", "deterministic_factor_scoring_v1"),
        "current_agent": "product_ranker",
        "status": "ranked",
    }
