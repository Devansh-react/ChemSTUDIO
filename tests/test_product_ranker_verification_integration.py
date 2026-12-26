"""Focused regression tests for ProductRanker -> Verifier selection.

Exercises the real ProductRanker agent, the real verifier, and the real
workflow retry/post-review middleware without database or live model calls.
Covers the RXN_006 and RXN_013 re-ranking regressions, ranked pass-through
selection, fallback behavior, invalid/duplicate exclusion, metadata
preservation, legacy compatibility, empty candidate sets, and verifier errors.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

import agents.verifier as verifier_module
import agents.supervisor as supervisor_module
import api.routes as routes
from agents.product_ranker_agent import product_ranker_agent
from agents.supervisor import SupervisorAgent
from agents.verifier import verifier_agent
from graph.state import create_prediction_state
from middleware.post_review import require_post_prediction_review
from middleware.retry import should_retry_prediction
from tools.chemistry.RDKit_tool import validate_smiles


GOLDEN_PATH = Path(__file__).resolve().parent / "golden_dataset" / "reactions.json"
GOLDEN_RECORDS = {
    record["reaction_id"]: record
    for record in json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))
}

FULL_PLAN = [
    "validator",
    "retriever",
    "pre_review",
    "predictor",
    "product_ranker",
    "verifier",
    "mechanism_inference",
    "confidence_assessment",
    "explainer",
]

# Real ReactionT5v2 candidates for the two golden reactions where
# ProductRanker re-orders away from the model's top-1.
RXN_006_SMILES = [
    "Cn1c(=O)c2c(nc(Br)n2CC(=O)Nc2cccc3ccccc23)n(C)c1=O",
    "Cn1c(=O)c2c(nc(Br)n2CC(=O)Nc2ccccn2)n(C)c1=O",
    "Cn1c(=O)c2c(nc(Br)n2CC(=O)Nc2cccc(Br)c2)n(C)c1=O",
    "Cn1c(=O)c2c(nc(Br)n2CC(=O)Nc2ccccc2)n(C)c1=O",
    "Cn1c(=O)c2c(nc(Br)n2CC(=O)Nc2ccccc2)n(C)c1=O",
]
RXN_013_SMILES = [
    "Cn1c(=O)c2[nH]c(C3CC3)nc2n(C)c1=O",
    "Cn1c(=O)c2[nH]c(C3CC(=O)N3c3ccc(S(N)(=O)=O)cc3)nc2n(C)c1=O",
    "Cn1c(=O)c2c(nc(Br)n2CCC(=O)Nc2ccc(S(N)(=O)=O)cc2)n(C)c1=O",
    "Cn1c(=O)c2[nH]c(C3CC3=O)nc2n(C)c1=O",
    "Cn1c(=O)c2c(nc(Br)n2CC(=O)Nc2ccc(S(N)(=O)=O)cc2)n(C)c1=O",
]


@pytest.fixture(autouse=True)
def _stub_auxiliary_verifiers(monkeypatch):
    monkeypatch.setattr(
        verifier_module,
        "verify_prediction_with_context",
        lambda *args, **kwargs: 1.0,
    )
    monkeypatch.setattr(
        verifier_module,
        "validate_mechanism",
        lambda *args, **kwargs: 1.0,
    )


def _validation_details(canonical: str | None, valid: bool, reasons=None):
    return {
        "rdkit_parse_valid": valid,
        "canonicalization_valid": valid,
        "smiles_is_valid": valid,
        "is_empty": False,
        "is_malformed": False,
        "is_reactant_duplicate": False,
        "is_valid": valid,
        "canonical_smiles": canonical,
        "reasons": list(reasons or ([] if valid else ["invalid_candidate"])),
    }


def _candidate(
    rank: int,
    smiles: str,
    score: float | None = None,
    *,
    valid: bool = True,
    rejected: bool = False,
    duplicate: bool = False,
    duplicate_of: int | None = None,
    rejection_reason: str | None = None,
) -> dict[str, Any]:
    if score is None:
        score = -0.1 * rank
    rdkit = validate_smiles(smiles) if isinstance(smiles, str) else {}
    canonical = rdkit.get("canonical_smiles")
    structurally_valid = valid and not rejected
    if valid and canonical is None:
        raise AssertionError(f"test fixture SMILES is invalid: {smiles}")
    return {
        "model_rank": rank,
        "smiles": smiles,
        "model_score": score,
        "canonical_smiles": canonical,
        "chemical_valid": valid,
        "rejected": rejected or not valid,
        "rejection_reason": (
            rejection_reason
            if rejected or not valid
            else None
        ) or ("rejected" if rejected else ("invalid_candidate" if not valid else None)),
        "validation_results": _validation_details(
            canonical,
            structurally_valid,
            reasons=(
                [rejection_reason]
                if rejected and rejection_reason
                else None
            ),
        ),
        "is_duplicate": duplicate,
        "duplicate_of_rank": duplicate_of,
    }


def _golden_candidates(
    reaction_id: str,
    smiles_list: list[str],
    *,
    duplicate_of: dict[int, int] | None = None,
) -> list[dict[str, Any]]:
    duplicate_of = duplicate_of or {}
    candidates = []
    for rank, smiles in enumerate(smiles_list, start=1):
        duplicate = rank in duplicate_of
        candidates.append(
            _candidate(
                rank,
                smiles,
                -0.01 * rank,
                duplicate=duplicate,
                duplicate_of=duplicate_of.get(rank),
            )
        )
    return candidates


def _metadata(
    candidates: list[dict[str, Any]],
    *,
    selected_rank: int | None = 1,
    model_reactants: str = "CCO",
    no_valid: bool = False,
    duplicate_groups: dict[str, list[int]] | None = None,
) -> dict[str, Any]:
    selected = next(
        (
            candidate
            for candidate in candidates
            if candidate.get("model_rank") == selected_rank
        ),
        None,
    ) if selected_rank is not None else None
    valid_count = sum(
        1
        for candidate in candidates
        if candidate.get("chemical_valid")
        and not candidate.get("rejected")
        and not candidate.get("is_duplicate")
    )
    invalid_count = sum(
        1
        for candidate in candidates
        if not candidate.get("chemical_valid") or candidate.get("rejected")
    )
    duplicate_count = sum(
        1 for candidate in candidates if candidate.get("is_duplicate")
    )
    return {
        "model": "ReactionT5v2-test",
        "version": "test",
        "model_reactants": model_reactants,
        "candidates": candidates,
        "candidate_validation": {
            "no_valid_candidate": no_valid,
            "total_candidates": len(candidates),
            "valid_candidate_count": valid_count,
            "invalid_candidate_count": invalid_count,
            "duplicate_candidate_count": duplicate_count,
            "selected_model_rank": (
                selected.get("model_rank") if selected else None
            ),
            "selected_model_score": (
                selected.get("model_score") if selected else None
            ),
            "selected_smiles": selected.get("smiles") if selected else None,
            "selected_canonical_smiles": (
                selected.get("canonical_smiles") if selected else None
            ),
            "duplicate_groups": duplicate_groups or {},
        },
        "selected_model_rank": (
            selected.get("model_rank") if selected else None
        ),
        "selected_model_score": (
            selected.get("model_score") if selected else None
        ),
        "selected_smiles": selected.get("smiles") if selected else None,
        "selected_canonical_smiles": (
            selected.get("canonical_smiles") if selected else None
        ),
    }


def _golden_state(
    reaction_id: str,
    candidates: list[dict[str, Any]],
    selected_rank: int,
    metadata: dict[str, Any],
) -> dict[str, Any]:
    record = GOLDEN_RECORDS[reaction_id]
    reactants = ".".join(record["canonical_reactant_smiles"])
    conditions = dict(record.get("conditions") or {})
    for key in ("reagents", "catalysts", "solvents"):
        if record.get(key):
            conditions[key] = list(record[key])
    selected = next(
        candidate
        for candidate in candidates
        if candidate["model_rank"] == selected_rank
    )
    return {
        "user_query": "Predict product",
        "task_type": "prediction",
        "smiles": reactants,
        "canonical_smiles": reactants,
        "conditions": conditions,
        "mechanism": record.get("mechanism"),
        "prediction": selected["smiles"],
        "confidence": None,
        "prediction_metadata": metadata,
        "retrieved_context": [],
        "warnings": [],
        "status": "predicted",
        "current_agent": "predictor",
        "retry_count": {
            "predictor": 0,
            "retriever": 0,
            "verifier": 0,
            "workflow": 0,
        },
    }


def _simple_state(
    metadata: dict[str, Any] | None,
    *,
    prediction: str = "CC=O",
    reactants: str = "CCO",
    conditions: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "user_query": "Predict product",
        "task_type": "prediction",
        "smiles": reactants,
        "canonical_smiles": reactants,
        "conditions": conditions or {"solvent": "DMF"},
        "mechanism": "test mechanism",
        "prediction": prediction,
        "confidence": None,
        "prediction_metadata": metadata,
        "retrieved_context": [],
        "warnings": [],
        "status": "predicted",
        "current_agent": "predictor",
        "retry_count": {
            "predictor": 0,
            "retriever": 0,
            "verifier": 0,
            "workflow": 0,
        },
    }


def _rank_and_verify(state: dict[str, Any]) -> dict[str, Any]:
    state.update(product_ranker_agent(state))
    state.update(verifier_agent(state))
    return state


# ---------------------------------------------------------------------------
# Golden RXN_006 and RXN_013 regressions
# ---------------------------------------------------------------------------


def _run_golden_reaction(reaction_id: str, smiles_list: list[str], **kwargs):
    candidates = _golden_candidates(reaction_id, smiles_list, **kwargs)
    record = GOLDEN_RECORDS[reaction_id]
    reactants = ".".join(record["canonical_reactant_smiles"])
    metadata = _metadata(
        candidates,
        selected_rank=1,
        model_reactants=reactants,
    )
    metadata_before = copy.deepcopy(metadata)
    state = _golden_state(reaction_id, candidates, 1, metadata)
    original_prediction = state["prediction"]

    state.update(product_ranker_agent(state))
    ranking = state["product_ranking"]
    ranked_top = ranking["candidates"][0]
    state.update(verifier_agent(state))
    return state, metadata_before, original_prediction, ranked_top


def test_rxn_006_ranker_top1_becomes_verified_final_prediction():
    state, metadata_before, original_prediction, ranked_top = (
        _run_golden_reaction(
            "RXN_006",
            RXN_006_SMILES,
            duplicate_of={5: 4},
        )
    )
    record = GOLDEN_RECORDS["RXN_006"]

    assert [c["model_rank"] for c in state["product_ranking"]["candidates"]] == [
        4,
        1,
        2,
        3,
    ]
    assert ranked_top["model_rank"] == 4
    assert ranked_top["rank_position"] == 1
    assert state["prediction"] == ranked_top["smiles"]
    assert state["prediction"] == record["canonical_product_smiles"]
    assert state["prediction"] != original_prediction
    assert state["original_prediction"] == original_prediction
    assert state["selected_candidate"]["model_rank"] == 4
    assert state["selected_candidate"]["rank_position"] == 1
    assert state["verification_status"] == "verified"
    assert state["status"] == "verified"
    assert state["validation_results"]["product_validation"] is True
    assert state["selection_metadata"]["selection_mode"] == "product_ranking"
    assert state["selection_metadata"]["selected_rank_position"] == 1
    assert state["selection_metadata"]["selected_model_rank"] == 4
    assert state["selection_metadata"]["fallback_used"] is False
    assert len(state["selection_metadata"]["candidate_attempts"]) == 1
    assert state["selection_metadata"]["candidate_attempts"][0]["passed"] is True
    assert state["verification_metadata"]["status"] == "verified"
    assert state["verification_metadata"]["mode"] == "product_ranking"
    assert state["verification_metadata"]["original_prediction"] == original_prediction
    assert state["verification_metadata"]["final_prediction"] == state["prediction"]
    assert not any(
        "Product validation failed" in warning
        for warning in state["warnings"]
    )
    # Original Phase-2 metadata (including the old selection) is preserved.
    assert state["prediction_metadata"] == metadata_before
    assert state["prediction_metadata"]["selected_model_rank"] == 1
    assert state["prediction_metadata"]["selected_smiles"] == original_prediction
    assert [
        c["model_rank"] for c in state["prediction_metadata"]["candidates"]
    ] == [1, 2, 3, 4, 5]


def test_rxn_013_ranker_top1_becomes_final_prediction():
    state, metadata_before, original_prediction, ranked_top = (
        _run_golden_reaction("RXN_013", RXN_013_SMILES)
    )

    assert [c["model_rank"] for c in state["product_ranking"]["candidates"]] == [
        2,
        3,
        1,
        5,
        4,
    ]
    assert ranked_top["model_rank"] == 2
    assert ranked_top["rank_position"] == 1
    assert state["prediction"] == ranked_top["smiles"]
    assert state["prediction"] != original_prediction
    assert state["original_prediction"] == original_prediction
    assert state["selected_candidate"]["model_rank"] == 2
    assert state["verification_status"] == "verified"
    assert state["validation_results"]["product_validation"] is True
    assert state["verification_metadata"]["selected_rank_position"] == 1
    assert state["prediction_metadata"] == metadata_before
    assert state["prediction_metadata"]["selected_model_rank"] == 1


# ---------------------------------------------------------------------------
# Ranked verification, passing selection, and fallback
# ---------------------------------------------------------------------------


def test_verifier_tests_ranked_candidates_in_order_and_selects_next_pass():
    candidates = [
        _candidate(1, "CC=O", -0.1),
        _candidate(2, "CCC=O", -0.2),
    ]
    metadata = _metadata(candidates, selected_rank=1)
    state = _simple_state(metadata, prediction="CC=O")
    state.update(product_ranker_agent(state))
    ranked = state["product_ranking"]["candidates"]
    assert len(ranked) == 2

    # Corrupt only the rank-1 ranked record. Its source candidate remains
    # valid, so verification must reject rank 1 and try rank 2.
    state["product_ranking"]["candidates"][0]["chemical_valid"] = False

    state.update(verifier_agent(state))

    assert state["prediction"] == ranked[1]["smiles"]
    assert state["selected_candidate"]["rank_position"] == 2
    assert state["selected_candidate"]["model_rank"] == ranked[1]["model_rank"]
    attempts = state["selection_metadata"]["candidate_attempts"]
    assert [attempt["rank_position"] for attempt in attempts] == [1, 2]
    assert [attempt["passed"] for attempt in attempts] == [False, True]
    assert attempts[0]["failure_reason"]
    assert state["selection_metadata"]["untested_ranked_candidates"] == 0
    assert state["verification_status"] == "verified"
    assert state["validation_results"]["product_validation"] is True


def test_ranked_fallback_preserves_original_prediction_as_unverified():
    candidates = [
        _candidate(1, "CC=O", -0.1),
        _candidate(2, "CCC=O", -0.2),
    ]
    metadata = _metadata(candidates, selected_rank=1)
    state = _simple_state(metadata, prediction="CC=O")
    state.update(product_ranker_agent(state))
    for ranked in state["product_ranking"]["candidates"]:
        ranked["chemical_valid"] = False

    state.update(verifier_agent(state))

    assert state["prediction"] == "CC=O"
    assert state["original_prediction"] == "CC=O"
    assert state["verification_status"] == "unverified"
    assert state["status"] == "unverified"
    assert state["validation_results"]["product_validation"] is False
    assert state["selected_candidate"] is None
    selection = state["selection_metadata"]
    assert selection["selection_mode"] == "ranked_fallback"
    assert selection["fallback_used"] is True
    assert selection["fallback_reason"] == "no ranked candidate passed verification"
    assert selection["selected_rank_position"] is None
    assert selection["selected_smiles"] is None
    assert [a["passed"] for a in selection["candidate_attempts"]] == [
        False,
        False,
    ]
    verification = state["verification_metadata"]
    assert verification["status"] == "unverified"
    assert verification["fallback_used"] is True
    assert verification["selected_smiles"] is None
    assert verification["original_prediction"] == "CC=O"
    assert verification["final_prediction"] == "CC=O"
    assert any(
        "Preserved original prediction as unverified fallback" in warning
        or "preserved original prediction as unverified fallback" in warning
        for warning in state["warnings"]
    )
    # Source metadata was never rewritten by the fallback.
    assert state["prediction_metadata"]["candidates"][0]["chemical_valid"] is True


# ---------------------------------------------------------------------------
# Invalid/duplicate exclusion and empty/all-invalid/all-rejected cases
# ---------------------------------------------------------------------------


def test_invalid_and_duplicate_candidates_never_selected():
    candidates = [
        _candidate(1, "not a smiles", -0.1, valid=False),
        _candidate(2, "CC=O", -0.2),
        _candidate(3, "CCC=O", -0.3),
        _candidate(
            4,
            "O=CC",
            -0.4,
            duplicate=True,
            duplicate_of=2,
        ),
    ]
    metadata = _metadata(
        candidates,
        selected_rank=2,
        duplicate_groups={"CC=O": [4]},
    )
    state = _simple_state(metadata, prediction="CC=O")
    state.update(product_ranker_agent(state))

    ranking = state["product_ranking"]
    assert ranking["total_eligible"] == 2
    assert ranking["total_excluded"] == 2
    assert {
        excluded["model_rank"] for excluded in ranking["excluded_candidates"]
    } == {1, 4}
    assert {
        ranked["model_rank"] for ranked in ranking["candidates"]
    } == {2, 3}

    state.update(verifier_agent(state))

    assert state["verification_status"] == "verified"
    assert state["validation_results"]["product_validation"] is True
    selected = state["selected_candidate"]
    assert selected["model_rank"] in {2, 3}
    assert selected["chemical_valid"] is True
    assert selected["rejected"] is False
    assert selected["is_duplicate"] is False
    assert state["prediction"] in {"CC=O", "CCC=O"}
    assert state["selection_metadata"]["selected_model_rank"] in {2, 3}


def test_empty_candidate_ranking_falls_back_unverified():
    metadata = _metadata([], selected_rank=None, no_valid=True)
    state = _simple_state(metadata, prediction="CC=O")
    state.update(product_ranker_agent(state))
    assert state["product_ranking"]["candidates"] == []

    state.update(verifier_agent(state))

    assert state["prediction"] == "CC=O"
    assert state["original_prediction"] == "CC=O"
    assert state["verification_status"] == "unverified"
    assert state["validation_results"]["product_validation"] is False
    assert state["selected_candidate"] is None
    assert state["selection_metadata"]["selection_mode"] == "ranked_fallback"
    assert state["selection_metadata"]["fallback_used"] is True
    assert state["selection_metadata"]["fallback_reason"] == (
        "no eligible ranked candidates"
    )
    assert state["selection_metadata"]["candidate_attempts"] == []
    assert state["selection_metadata"]["ranked_candidate_count"] == 0
    assert any(
        "no eligible ranked candidates" in warning
        and "unverified fallback" in warning
        for warning in state["warnings"]
    )


def test_all_invalid_and_all_rejected_candidates_fall_back_unverified():
    candidates = [
        _candidate(1, "not a smiles", -0.1, valid=False),
        _candidate(
            2,
            "CC=O",
            -0.2,
            valid=True,
            rejected=True,
            rejection_reason="no_reaction: product matches reactant CCO",
        ),
    ]
    metadata = _metadata(candidates, selected_rank=None, no_valid=True)
    state = _simple_state(metadata, prediction="CC=O")
    state.update(product_ranker_agent(state))

    ranking = state["product_ranking"]
    assert ranking["candidates"] == []
    assert ranking["total_eligible"] == 0
    assert ranking["total_excluded"] == 2

    state.update(verifier_agent(state))

    assert state["prediction"] == "CC=O"
    assert state["verification_status"] == "unverified"
    assert state["validation_results"]["product_validation"] is False
    assert state["selected_candidate"] is None
    assert state["selection_metadata"]["fallback_used"] is True
    assert state["selection_metadata"]["candidate_attempts"] == []
    assert state["verification_metadata"]["status"] == "unverified"


# ---------------------------------------------------------------------------
# Legacy compatibility / missing ranking metadata
# ---------------------------------------------------------------------------


def test_missing_ranking_metadata_uses_legacy_candidate_verification():
    candidates = [_candidate(1, "CC=O", -0.1)]
    metadata = _metadata(candidates, selected_rank=1)
    state = _simple_state(metadata, prediction="CC=O")
    state["product_ranking"] = None

    state.update(verifier_agent(state))

    assert state["prediction"] == "CC=O"
    assert state["original_prediction"] == "CC=O"
    assert state["verification_status"] == "verified"
    assert state["status"] == "verified"
    assert state["validation_results"]["product_validation"] is True
    assert state["selection_metadata"]["selection_mode"] == "legacy_verification"
    assert state["selection_metadata"]["selection_source"] == "original_prediction"
    assert state["selection_metadata"]["selected_model_rank"] == 1
    assert state["selected_candidate"]["model_rank"] == 1
    assert state["verification_metadata"]["mode"] == "legacy_verification"
    assert state["verification_metadata"]["fallback_used"] is False


def test_legacy_metadata_without_candidates_still_verifies_by_smiles():
    metadata = {"model": "fake-predictor", "version": "test"}
    state = _simple_state(metadata, prediction="CC=O")
    state["product_ranking"] = None

    state.update(verifier_agent(state))

    assert state["prediction"] == "CC=O"
    assert state["verification_status"] == "verified"
    assert state["validation_results"]["product_validation"] is True
    assert state["selection_metadata"]["selection_mode"] == "legacy_verification"
    assert state["verification_metadata"]["fallback_used"] is False


# ---------------------------------------------------------------------------
# Verifier errors
# ---------------------------------------------------------------------------


def test_rdkit_error_on_first_ranked_candidate_tries_next(monkeypatch):
    candidates = [
        _candidate(1, "CC=O", -0.1),
        _candidate(2, "CCC=O", -0.2),
    ]
    metadata = _metadata(candidates, selected_rank=1)
    state = _simple_state(metadata, prediction="CC=O")
    state.update(product_ranker_agent(state))
    ranked = state["product_ranking"]["candidates"]
    failing_smiles = ranked[0]["smiles"]
    real_validate = verifier_module.validate_smiles

    def flaky_validate(smiles):
        if smiles == failing_smiles:
            raise RuntimeError("rdkit exploded")
        return real_validate(smiles)

    monkeypatch.setattr(verifier_module, "validate_smiles", flaky_validate)

    state.update(verifier_agent(state))

    assert state["prediction"] == ranked[1]["smiles"]
    attempts = state["selection_metadata"]["candidate_attempts"]
    assert attempts[0]["passed"] is False
    assert attempts[0]["failure_reason"] == "SMILES validation failed"
    assert attempts[1]["passed"] is True
    assert state["verification_status"] == "verified"
    assert state["validation_results"]["product_validation"] is True


def test_verifier_exception_on_rank1_tries_rank2(monkeypatch):
    candidates = [
        _candidate(1, "CC=O", -0.1),
        _candidate(2, "CCC=O", -0.2),
    ]
    metadata = _metadata(candidates, selected_rank=1)
    state = _simple_state(metadata, prediction="CC=O")
    state.update(product_ranker_agent(state))
    ranked = state["product_ranking"]["candidates"]
    real_verify = verifier_module._verify_ranked_candidate

    def flaky_verify(ranked_candidate, metadata_, expected_position):
        if expected_position == 1:
            raise RuntimeError("verifier internal error")
        return real_verify(ranked_candidate, metadata_, expected_position)

    monkeypatch.setattr(
        verifier_module,
        "_verify_ranked_candidate",
        flaky_verify,
    )

    state.update(verifier_agent(state))

    assert state["prediction"] == ranked[1]["smiles"]
    attempts = state["selection_metadata"]["candidate_attempts"]
    assert attempts[0]["passed"] is False
    assert attempts[0]["error_type"] == "RuntimeError"
    assert "raised RuntimeError" in attempts[0]["failure_reason"]
    assert attempts[1]["passed"] is True
    assert state["verification_status"] == "verified"


def test_verifier_errors_on_all_candidates_fall_back_explicitly(monkeypatch):
    candidates = [
        _candidate(1, "CC=O", -0.1),
        _candidate(2, "CCC=O", -0.2),
    ]
    metadata = _metadata(candidates, selected_rank=1)
    state = _simple_state(metadata, prediction="CC=O")
    state.update(product_ranker_agent(state))

    def always_fail(ranked_candidate, metadata_, expected_position):
        raise RuntimeError("verifier unavailable")

    monkeypatch.setattr(
        verifier_module,
        "_verify_ranked_candidate",
        always_fail,
    )

    state.update(verifier_agent(state))

    assert state["prediction"] == "CC=O"
    assert state["verification_status"] == "unverified"
    assert state["validation_results"]["product_validation"] is False
    assert state["selected_candidate"] is None
    attempts = state["selection_metadata"]["candidate_attempts"]
    assert len(attempts) == 2
    assert all(attempt["error_type"] == "RuntimeError" for attempt in attempts)
    assert any(
        "preserved original prediction as unverified fallback" in warning
        for warning in state["warnings"]
    )


# ---------------------------------------------------------------------------
# Workflow integration (real ProductRanker + real verifier)
# ---------------------------------------------------------------------------


def _workflow_registry(
    calls: list[str],
    *,
    predictor=None,
    ranker=None,
    verifier=None,
) -> dict[str, Any]:
    def simple_node(name: str, status: str, **extra):
        def call(state):
            calls.append(name)
            return {"status": status, "current_agent": name, **extra}

        return call

    def default_predictor(state):
        calls.append("predictor")
        record = GOLDEN_RECORDS["RXN_006"]
        candidates = _golden_candidates(
            "RXN_006",
            RXN_006_SMILES,
            duplicate_of={5: 4},
        )
        metadata = _metadata(
            candidates,
            selected_rank=1,
            model_reactants=".".join(record["canonical_reactant_smiles"]),
        )
        return {
            "status": "predicted",
            "current_agent": "predictor",
            "prediction": candidates[0]["smiles"],
            "confidence": 0.9,
            "mechanism": GOLDEN_RECORDS["RXN_006"]["mechanism"],
            "prediction_metadata": metadata,
        }

    def default_ranker(state):
        calls.append("product_ranker")
        return product_ranker_agent(state)

    def tracked_verifier(state):
        calls.append("verifier")
        return verifier_agent(state)

    return {
        "validator": {
            "callable": simple_node(
                "validator",
                "validated",
                canonical_smiles=".".join(
                    GOLDEN_RECORDS["RXN_006"]["canonical_reactant_smiles"]
                ),
            ),
            "middleware": [],
        },
        "retriever": {
            "callable": simple_node(
                "retriever",
                "retrieved",
                retrieved_context=[],
                external_doc_available=False,
            ),
            "middleware": [],
        },
        "pre_review": {
            "callable": simple_node("pre_review", "pre_reviewed"),
            "middleware": [],
        },
        "predictor": {
            "callable": predictor or default_predictor,
            "middleware": [],
        },
        "product_ranker": {
            "callable": ranker or default_ranker,
            "middleware": [],
        },
        "verifier": {
            "callable": verifier or tracked_verifier,
            "middleware": [
                {
                    "name": "retry",
                    "position": "after",
                    "callable": should_retry_prediction,
                },
                {
                    "name": "post_review",
                    "position": "after",
                    "callable": require_post_prediction_review,
                },
            ],
        },
        "mechanism_inference": {
            "callable": simple_node(
                "mechanism_inference",
                "mechanism_inferred",
                mechanism_inference={
                    "mechanism": "SN2",
                    "confidence_level": "high",
                    "evidence": [],
                    "reasoning": "test inference",
                    "candidate_scores": {},
                    "factors": {},
                    "version": "1.0.0",
                },
            ),
            "middleware": [],
        },
        "confidence_assessment": {
            "callable": simple_node(
                "confidence_assessment",
                "confidence_assessed",
                confidence_assessment={
                    "confidence_level": "high",
                    "raw_index": 85.0,
                    "signal_scores": {},
                    "weights": {},
                    "uncertainty_indicators": [],
                    "version": "1.0.0",
                },
                confidence_level="high",
            ),
            "middleware": [],
        },
        "explainer": {
            "callable": simple_node(
                "explainer",
                "explained",
                explanation_report="Structured explanation",
            ),
            "middleware": [],
        },
    }


def _workflow_state(record: dict[str, Any]) -> dict[str, Any]:
    reactants = ".".join(record["canonical_reactant_smiles"])
    conditions = dict(record.get("conditions") or {})
    for key in ("reagents", "catalysts", "solvents"):
        if record.get(key):
            conditions[key] = list(record[key])
    state = create_prediction_state(reactants, conditions, record.get("mechanism"))
    state["canonical_smiles"] = reactants
    state["skip_human_review"] = True
    return state


def test_supervisor_workflow_returns_ranker_top1_as_final_prediction(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(
        supervisor_module,
        "AGENT_REGISTRY",
        _workflow_registry(calls),
    )

    result = SupervisorAgent().run(_workflow_state(GOLDEN_RECORDS["RXN_006"]))

    assert result["status"] == "completed"
    assert result["workflow_plan"] == FULL_PLAN
    assert calls == FULL_PLAN
    assert result["retry_count"]["predictor"] == 0
    ranking = result["product_ranking"]
    assert [c["model_rank"] for c in ranking["candidates"]] == [4, 1, 2, 3]
    assert result["prediction"] == ranking["candidates"][0]["smiles"]
    assert result["prediction"] == GOLDEN_RECORDS["RXN_006"][
        "canonical_product_smiles"
    ]
    assert result["original_prediction"] == RXN_006_SMILES[0]
    assert result["selected_candidate"]["model_rank"] == 4
    assert result["verification_status"] == "verified"
    assert result["validation_results"]["product_validation"] is True
    assert result["selection_metadata"]["selection_mode"] == "product_ranking"
    assert result["verification_metadata"]["mode"] == "product_ranking"
    assert len(result["prediction_metadata"]["candidates"]) == 5
    assert result["prediction_metadata"]["selected_model_rank"] == 1


def test_supervisor_workflow_unverified_fallback_after_retry_exhaustion(
    monkeypatch,
):
    calls: list[str] = []

    def corrupt_ranking_ranker(state):
        calls.append("product_ranker")
        update = product_ranker_agent(state)
        for candidate in update["product_ranking"]["candidates"]:
            candidate["chemical_valid"] = False
        return update

    monkeypatch.setattr(
        supervisor_module,
        "AGENT_REGISTRY",
        _workflow_registry(calls, ranker=corrupt_ranking_ranker),
    )

    result = SupervisorAgent().run(_workflow_state(GOLDEN_RECORDS["RXN_006"]))

    assert result["status"] == "completed"
    assert result["retry_count"]["predictor"] == 3
    assert calls == [
        "validator",
        "retriever",
        "pre_review",
        "predictor",
        "product_ranker",
        "verifier",
        "predictor",
        "product_ranker",
        "verifier",
        "predictor",
        "product_ranker",
        "verifier",
        "predictor",
        "product_ranker",
        "verifier",
        "mechanism_inference",
        "confidence_assessment",
        "explainer",
    ]
    assert result["prediction"] == RXN_006_SMILES[0]
    assert result["original_prediction"] == RXN_006_SMILES[0]
    assert result["verification_status"] == "unverified"
    assert result["validation_results"]["product_validation"] is False
    assert result["selected_candidate"] is None
    assert result["selection_metadata"]["selection_mode"] == "ranked_fallback"
    assert result["selection_metadata"]["fallback_used"] is True
    assert any(
        "preserved original prediction as unverified fallback" in warning
        for warning in result["warnings"]
    )
    assert any(
        "Human review recommended: product_validation_failed" in warning
        for warning in result["warnings"]
    )


# ---------------------------------------------------------------------------
# API response exposure
# ---------------------------------------------------------------------------


def _api_result(*, ranked_selection: bool) -> dict[str, Any]:
    original = RXN_006_SMILES[0]
    final = RXN_006_SMILES[3] if ranked_selection else original
    candidates = _golden_candidates(
        "RXN_006",
        RXN_006_SMILES,
        duplicate_of={5: 4},
    )
    metadata = _metadata(
        candidates,
        selected_rank=1,
        model_reactants=".".join(
            GOLDEN_RECORDS["RXN_006"]["canonical_reactant_smiles"]
        ),
    )
    ranking = {
        "candidates": [
            {
                **candidates[3],
                "rank_position": 1,
                "final_score": 70.19,
                "factor_scores": {"model_rank": 20.0},
            },
            {
                **candidates[0],
                "rank_position": 2,
                "final_score": 50.67,
                "factor_scores": {"model_rank": 80.0},
            },
        ],
        "excluded_candidates": [candidates[4]],
        "ranking_method": "deterministic_factor_scoring_v1",
        "ranking_version": "1.0.0",
        "total_eligible": 2,
        "total_excluded": 1,
    }
    selected = {
        **candidates[3],
        "rank_position": 1,
        "chemical_valid": True,
        "rejected": False,
        "is_duplicate": False,
    } if ranked_selection else None
    selection_metadata = {
        "selection_mode": (
            "product_ranking" if ranked_selection else "ranked_fallback"
        ),
        "selection_source": (
            "product_ranking" if ranked_selection else "original_prediction"
        ),
        "fallback_used": not ranked_selection,
        "fallback_reason": (
            None if ranked_selection else "no ranked candidate passed verification"
        ),
        "original_prediction": original,
        "final_prediction": final,
    }
    verification_metadata = {
        "status": "verified" if ranked_selection else "unverified",
        "mode": (
            "product_ranking" if ranked_selection else "ranked_fallback"
        ),
        "product_validation": ranked_selection,
        "fallback_used": not ranked_selection,
        "fallback_reason": (
            None if ranked_selection else "no ranked candidate passed verification"
        ),
        "original_prediction": original,
        "final_prediction": final,
    }
    return {
        "status": "completed",
        "prediction": final,
        "confidence": 0.9,
        "mechanism": "SN2",
        "explanation_report": "Explanation report",
        "prediction_metadata": metadata,
        "document_ids": [],
        "ingestion_results": [],
        "retrieved_context": [],
        "product_ranking": ranking,
        "product_ranking_version": "1.0.0",
        "product_ranking_method": "deterministic_factor_scoring_v1",
        "original_prediction": original,
        "selected_candidate": selected,
        "selection_metadata": selection_metadata,
        "verification_metadata": verification_metadata,
        "verification_status": (
            "verified" if ranked_selection else "unverified"
        ),
        "validation_results": {
            "product_validation": ranked_selection,
            "retrieved_context_validation": True,
            "mechanism_validation": True,
        },
        "validation_scores": {
            "context_score": 1.0,
            "mechanism_score": 1.0,
        },
        "warnings": [] if ranked_selection else [
            "Product validation failed: no ranked candidate passed verification; "
            "preserved original prediction as unverified fallback."
        ],
    }


def test_api_response_exposes_selected_candidate_and_preserves_metadata():
    result = _api_result(ranked_selection=True)

    response = routes._build_prediction_response(result)

    assert response.success is True
    assert response.prediction == RXN_006_SMILES[3]
    assert response.verification["status"] == "verified"
    assert response.verification["results"]["product_validation"] is True
    metadata = response.metadata
    assert metadata["selected_model_rank"] == 1
    assert metadata["selected_smiles"] == RXN_006_SMILES[0]
    assert len(metadata["candidates"]) == 5
    assert metadata["original_prediction"] == RXN_006_SMILES[0]
    assert metadata["selected_candidate"]["model_rank"] == 4
    assert metadata["selection_metadata"]["selection_mode"] == "product_ranking"
    assert metadata["verification_metadata"]["mode"] == "product_ranking"
    assert metadata["verification_status"] == "verified"
    assert metadata["product_ranking_version"] == "1.0.0"
    assert metadata["product_ranking_method"] == (
        "deterministic_factor_scoring_v1"
    )
    assert metadata["product_ranking"]["candidates"][0]["model_rank"] == 4
    assert metadata["product_ranking"]["total_eligible"] == 2


def test_api_response_unverified_fallback_is_not_reported_as_success():
    result = _api_result(ranked_selection=False)

    response = routes._build_prediction_response(result)

    assert response.success is False
    assert response.prediction == RXN_006_SMILES[0]
    assert response.verification["status"] == "unverified"
    assert response.verification["results"]["product_validation"] is False
    metadata = response.metadata
    assert metadata["selected_candidate"] is None
    assert metadata["original_prediction"] == RXN_006_SMILES[0]
    assert metadata["selection_metadata"]["fallback_used"] is True
    assert metadata["verification_status"] == "unverified"
    assert response.warnings
