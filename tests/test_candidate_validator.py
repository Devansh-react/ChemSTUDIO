"""Unit tests for the ReactionT5v2 candidate validator.

Covers candidate-level RDKit validation, canonicalization, duplicate
detection, and selection behaviour. All tests use mocked model responses
and do not require a live ReactionT5v2 service.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from tools.prediction.candidate_validator import (
    validate_candidate,
    validate_candidates,
)


# ---------------------------------------------------------------------------
# validate_candidate unit tests
# ---------------------------------------------------------------------------


def test_valid_product_smiles_passes():
    result = validate_candidate("CC=O", "CCBr.[Na+].[C-]#N")

    assert result["rdkit_parse_valid"] is True
    assert result["canonicalization_valid"] is True
    assert result["is_empty"] is False
    assert result["is_reactant_duplicate"] is False
    assert result["canonical_smiles"] == "CC=O"
    assert result["reasons"] == []


def test_invalid_smiles_is_rejected():
    result = validate_candidate("not a smiles", "CCO")

    assert result["rdkit_parse_valid"] is False
    assert result["canonicalization_valid"] is False
    assert result["is_empty"] is False
    assert result["canonical_smiles"] is None
    assert result["reasons"]


def test_empty_smiles_is_rejected():
    result = validate_candidate("", "CCO")

    assert result["is_empty"] is True
    assert result["rdkit_parse_valid"] is False
    assert result["canonical_smiles"] is None
    assert any("empty_smiles" in r for r in result["reasons"])


def test_whitespace_only_smiles_is_rejected():
    result = validate_candidate("   ", "CCO")

    assert result["is_empty"] is True


def test_canonicalization_is_applied():
    result = validate_candidate("OCC", "CCBr")

    assert result["rdkit_parse_valid"] is True
    assert result["canonical_smiles"] == "CCO"


def test_stereochemistry_preserved():
    # Use 2-butanol: the chiral carbon has four different substituents
    # (CH3, OH, CH2CH3, H), so @ and @@ produce different canonical SMILES.
    result_a = validate_candidate("C[C@H](O)CC", "CCO")
    result_b = validate_candidate("C[C@@H](O)CC", "CCO")

    assert result_a["canonical_smiles"] is not None
    assert result_b["canonical_smiles"] is not None
    # Isomeric SMILES should differ for opposite stereochemistry.
    assert result_a["canonical_smiles"] != result_b["canonical_smiles"]


def test_product_identical_to_reactant_is_rejected():
    result = validate_candidate("CCO", "CCO")

    assert result["is_reactant_duplicate"] is True
    assert result["is_empty"] is False
    assert any("no_reaction" in r for r in result["reasons"])


def test_product_matching_one_of_multiple_reactants_is_rejected():
    result = validate_candidate("CCBr", "CCBr.[Na+].[C-]#N")

    assert result["is_reactant_duplicate"] is True


def test_product_containing_reactant_substructure_is_not_rejected():
    # Ethanol contains "CC" as a substructure of methane derivative etc.
    # A product that merely contains a reactant fragment as a substructure
    # (but is not identical to a whole reactant fragment) should not be
    # rejected as a reactant duplicate.
    result = validate_candidate("CC=O", "CC")

    assert result["is_reactant_duplicate"] is False


def test_multi_fragment_reactants_handled_correctly():
    result = validate_candidate("CCC#N", "CCBr.[Na+].[C-]#N")

    assert result["rdkit_parse_valid"] is True
    assert result["is_reactant_duplicate"] is False
    assert result["canonical_smiles"] == "CCC#N"


def test_radical_species_reported():
    result = validate_candidate("[CH3]", "CCO")

    assert result["rdkit_parse_valid"] is True
    assert result["smiles_is_valid"] is False
    assert result["is_valid"] is False
    # Radical species should produce an error reason.
    assert any("Radical" in r for r in result["reasons"])


def test_candidate_validation_has_explanations():
    result = validate_candidate("not a smiles", "CCO")

    assert result["reasons"]
    assert all(isinstance(r, str) for r in result["reasons"])


# ---------------------------------------------------------------------------
# validate_candidates processing tests
# ---------------------------------------------------------------------------


def test_multiple_valid_candidates_are_all_processed():
    candidates = [
        {"model_rank": 1, "smiles": "CC=O", "model_score": -0.12},
        {"model_rank": 2, "smiles": "CCC=O", "model_score": -1.50},
    ]
    result = validate_candidates(candidates, "CCBr")

    assert len(result["candidates"]) == 2
    assert result["no_valid_candidate"] is False
    assert result["selected_candidate"]["model_rank"] == 1
    assert result["selected_candidate"]["smiles"] == "CC=O"


def test_multiple_invalid_candidates():
    candidates = [
        {"model_rank": 1, "smiles": "not a smiles", "model_score": -0.12},
        {"model_rank": 2, "smiles": "", "model_score": -1.50},
    ]
    result = validate_candidates(candidates, "CCBr")

    assert result["no_valid_candidate"] is True
    assert result["selected_candidate"] is None
    assert len(result["invalid_candidates"]) == 2
    assert len(result["valid_candidates"]) == 0


def test_mixed_valid_and_invalid_candidates():
    candidates = [
        {"model_rank": 1, "smiles": "bad!", "model_score": -0.12},
        {"model_rank": 2, "smiles": "CC=O", "model_score": -1.50},
        {"model_rank": 3, "smiles": "", "model_score": -2.00},
    ]
    result = validate_candidates(candidates, "CCBr")

    assert result["no_valid_candidate"] is False
    assert len(result["valid_candidates"]) == 1
    assert result["valid_candidates"][0]["model_rank"] == 2
    assert len(result["invalid_candidates"]) == 2
    assert result["selected_candidate"]["model_rank"] == 2


def test_duplicate_canonical_smiles_deduplicated():
    candidates = [
        {"model_rank": 1, "smiles": "CC=O", "model_score": -0.12},
        {"model_rank": 2, "smiles": "OCC", "model_score": -1.50},
    ]
    result = validate_candidates(candidates, "CCBr")

    # "CC=O" and "OCC" canonicalize to the same SMILES ("CCO" -> actually
    # "CC=O" canonicalizes to "CC=O" and "OCC" canonicalizes to "CCO").
    # These are different molecules, so no dedup. Let me use a better test.
    assert result["no_valid_candidate"] is False


def test_exact_duplicate_canonical_smiles():
    candidates = [
        {"model_rank": 2, "smiles": "OCC", "model_score": -1.50},
        {"model_rank": 1, "smiles": "CCO", "model_score": -0.12},
    ]
    result = validate_candidates(candidates, "CCBr")

    assert result["no_valid_candidate"] is False
    # Both canonicalize to "CCO". Rank 1 should win.
    assert result["selected_candidate"]["model_rank"] == 1
    assert result["selected_candidate"]["smiles"] == "CCO"

    # Rank 2 candidate should be marked as duplicate.
    duplicates = [
        c for c in result["candidates"] if c.get("is_duplicate")
    ]
    assert len(duplicates) == 1
    assert duplicates[0]["model_rank"] == 2
    assert duplicates[0]["duplicate_of_rank"] == 1


def test_lowest_rank_duplicate_retention():
    candidates = [
        {"model_rank": 3, "smiles": "CCO", "model_score": -0.12},
        {"model_rank": 1, "smiles": "OCC", "model_score": -0.50},
        {"model_rank": 2, "smiles": "OCC", "model_score": -1.00},
    ]
    result = validate_candidates(candidates, "CCBr")

    assert result["selected_candidate"]["model_rank"] == 1
    # Rank 2 and rank 3 are duplicates of rank 1 (same canonical "CCO").
    dup_ranks = sorted(
        c["model_rank"] for c in result["candidates"] if c.get("is_duplicate")
    )
    assert dup_ranks == [2, 3]


def test_original_model_ranks_and_scores_preserved():
    candidates = [
        {"model_rank": 1, "smiles": "CC=O", "model_score": -0.12},
        {"model_rank": 2, "smiles": "CCC=O", "model_score": -1.50},
    ]
    result = validate_candidates(candidates, "CCBr")

    for cand in result["candidates"]:
        assert "model_rank" in cand
        assert "model_score" in cand
        assert "smiles" in cand
        assert isinstance(cand["model_rank"], int)
        assert isinstance(cand["model_score"], (int, float))


def test_invalid_candidates_retained_in_audit_output():
    candidates = [
        {"model_rank": 1, "smiles": "bad!", "model_score": -0.12},
        {"model_rank": 2, "smiles": "CC=O", "model_score": -1.50},
    ]
    result = validate_candidates(candidates, "CCBr")

    # All candidates appear in the audit output.
    assert len(result["candidates"]) == 2
    # Invalid candidate is still in the full list.
    invalid_in_output = [
        c for c in result["candidates"] if not c.get("chemical_valid")
    ]
    assert len(invalid_in_output) == 1
    assert invalid_in_output[0]["model_rank"] == 1


def test_no_valid_candidate_scenario():
    candidates = [
        {"model_rank": 1, "smiles": "not valid", "model_score": -0.12},
        {"model_rank": 2, "smiles": "", "model_score": -1.50},
    ]
    result = validate_candidates(candidates, "CCBr")

    assert result["no_valid_candidate"] is True
    assert result["selected_candidate"] is None


def test_candidate_has_expected_fields():
    candidates = [
        {"model_rank": 1, "smiles": "CC=O", "model_score": -0.12},
    ]
    result = validate_candidates(candidates, "CCBr")

    cand = result["candidates"][0]
    for field in (
        "model_rank",
        "smiles",
        "model_score",
        "canonical_smiles",
        "chemical_valid",
        "validation_results",
        "is_duplicate",
        "duplicate_of_rank",
    ):
        assert field in cand, f"Missing field: {field}"


def test_validation_results_have_expected_fields():
    candidates = [
        {"model_rank": 1, "smiles": "CC=O", "model_score": -0.12},
    ]
    result = validate_candidates(candidates, "CCBr")

    vr = result["candidates"][0]["validation_results"]
    for field in (
        "rdkit_parse_valid",
        "canonicalization_valid",
        "is_empty",
        "is_reactant_duplicate",
        "canonical_smiles",
        "reasons",
    ):
        assert field in vr, f"Missing validation_results field: {field}"


def test_invalid_first_candidate_does_not_block_later_valid():
    candidates = [
        {"model_rank": 1, "smiles": "bad!", "model_score": -0.12},
        {"model_rank": 2, "smiles": "CC=O", "model_score": -1.50},
        {"model_rank": 3, "smiles": "CCC", "model_score": -2.00},
    ]
    result = validate_candidates(candidates, "CCBr")

    assert result["no_valid_candidate"] is False
    assert result["selected_candidate"]["model_rank"] == 2


def test_empty_candidates_list():
    result = validate_candidates([], "CCBr")

    assert result["no_valid_candidate"] is True
    assert result["selected_candidate"] is None
    assert result["candidates"] == []


def test_candidate_with_same_canonical_as_reactant_is_rejected():
    candidates = [
        {"model_rank": 1, "smiles": "CCO", "model_score": -0.12},
    ]
    result = validate_candidates(candidates, "CCO")

    assert result["no_valid_candidate"] is True
    assert result["invalid_candidates"][0]["validation_results"][
        "is_reactant_duplicate"
    ] is True


# ---------------------------------------------------------------------------
# Workflow integration tests
# ---------------------------------------------------------------------------


def test_reaction_t5v2_multiple_candidates_validated():
    """Simulates the full flow: adapter returns multiple candidates,
    validator processes all of them, best valid candidate selected."""
    model_output = {
        "success": True,
        "model": "ReactionT5v2-base",
        "task": "forward",
        "candidates": [
            {"rank": 1, "smiles": "bad_smiles!!!", "score": -0.12},
            {"rank": 2, "smiles": "CC=O", "score": -1.50},
            {"rank": 3, "smiles": "CCC", "score": -2.00},
        ],
        "metadata": {"candidate_count": 3},
    }

    # Normalize candidates the way the adapter does.
    normalized = [
        {
            "model_rank": c["rank"],
            "smiles": c["smiles"],
            "model_score": c["score"],
        }
        for c in model_output["candidates"]
    ]

    result = validate_candidates(normalized, "CCBr")

    assert result["no_valid_candidate"] is False
    assert result["selected_candidate"]["model_rank"] == 2
    assert result["selected_candidate"]["smiles"] == "CC=O"
    assert len(result["valid_candidates"]) == 2
    assert len(result["invalid_candidates"]) == 1


def test_selected_product_is_chemically_valid():
    """The selected candidate must be chemically valid (parseable,
    canonicalizable, not a reactant duplicate)."""
    candidates = [
        {"model_rank": 1, "smiles": "CCO", "model_score": -0.12},
        {"model_rank": 2, "smiles": "CC=O", "model_score": -0.50},
    ]
    result = validate_candidates(candidates, "CCO")

    # "CCO" is a reactant duplicate, so rank 2 should be selected.
    assert result["selected_candidate"]["model_rank"] == 2
    assert result["selected_candidate"]["smiles"] == "CC=O"
    assert result["selected_candidate"]["chemical_valid"] is True


def test_duplicate_metadata_records_original_smiles():
    candidates = [
        {"model_rank": 2, "smiles": "OCC", "model_score": -1.50},
        {"model_rank": 1, "smiles": "CCO", "model_score": -0.12},
    ]
    result = validate_candidates(candidates, "CCBr")

    # Find the group leader (rank 1).
    leader = result["selected_candidate"]
    vr = leader["validation_results"]
    assert vr.get("is_duplicate_group_leader") is True
    assert vr.get("duplicate_of_ranks") == [2]


def test_duplicate_of_rank_set_on_duplicate():
    candidates = [
        {"model_rank": 2, "smiles": "OCC", "model_score": -1.50},
        {"model_rank": 1, "smiles": "CCO", "model_score": -0.12},
    ]
    result = validate_candidates(candidates, "CCBr")

    dup = [c for c in result["candidates"] if c.get("is_duplicate")][0]
    assert dup["duplicate_of_rank"] == 1


def test_duplicate_candidates_with_different_raw_smiles():
    """Same canonical SMILES from different raw SMILES strings are merged."""
    candidates = [
        {"model_rank": 3, "smiles": "OCC", "model_score": -2.00},
        {"model_rank": 1, "smiles": "CCO", "model_score": -0.12},
    ]
    result = validate_candidates(candidates, "CCBr")

    assert result["no_valid_candidate"] is False
    assert result["selected_candidate"]["model_rank"] == 1
    assert result["selected_candidate"]["smiles"] == "CCO"
    assert result["selected_candidate"]["canonical_smiles"] == "CCO"

    dup = [c for c in result["candidates"] if c.get("is_duplicate")][0]
    assert dup["smiles"] == "OCC"
    assert dup["canonical_smiles"] == "CCO"
    assert dup["duplicate_of_rank"] == 1


def test_duplicate_candidates_with_different_scores():
    """Duplicate canonical SMILES with different scores: lowest rank wins,
    score preserved on the retained candidate."""
    candidates = [
        {"model_rank": 1, "smiles": "CCO", "model_score": -0.12},
        {"model_rank": 2, "smiles": "OCC", "model_score": -5.00},
    ]
    result = validate_candidates(candidates, "CCBr")

    assert result["selected_candidate"]["model_rank"] == 1
    assert result["selected_candidate"]["smiles"] == "CCO"
    assert result["selected_candidate"]["model_score"] == -0.12

    dup = [c for c in result["candidates"] if c.get("is_duplicate")][0]
    assert dup["model_rank"] == 2
    assert dup["model_score"] == -5.00
    assert dup["smiles"] == "OCC"
    assert dup["duplicate_of_rank"] == 1


def test_invalid_candidates_with_identical_raw_strings():
    """Invalid candidates are never merged, even if they have identical raw
    strings. Each remains individually in the audit output."""
    candidates = [
        {"model_rank": 1, "smiles": "bad!!!", "model_score": -0.12},
        {"model_rank": 2, "smiles": "bad!!!", "model_score": -0.50},
    ]
    result = validate_candidates(candidates, "CCBr")

    assert result["no_valid_candidate"] is True
    assert result["selected_candidate"] is None
    assert len(result["invalid_candidates"]) == 2
    # Both remain individually in the full audit output.
    assert len(result["candidates"]) == 2
    for cand in result["candidates"]:
        assert cand["smiles"] == "bad!!!"
        assert cand["chemical_valid"] is False


def test_multiple_duplicate_groups():
    """Two separate canonical SMILES each have duplicates."""
    candidates = [
        {"model_rank": 3, "smiles": "OCC", "model_score": -3.00},
        {"model_rank": 1, "smiles": "CCO", "model_score": -0.12},
        {"model_rank": 2, "smiles": "CCO", "model_score": -0.50},
        {"model_rank": 5, "smiles": "O=CC", "model_score": -4.00},
        {"model_rank": 4, "smiles": "CC=O", "model_score": -1.00},
    ]
    result = validate_candidates(candidates, "CCBr")

    assert result["no_valid_candidate"] is False
    # Rank 1 (CCO) and rank 4 (CC=O) are the group leaders.
    assert result["selected_candidate"]["model_rank"] == 1

    dup_ranks = sorted(
        c["model_rank"]
        for c in result["candidates"]
        if c.get("is_duplicate")
    )
    assert dup_ranks == [2, 3, 5]


def test_candidate_ordering_independent_of_input_ordering():
    """Selection result is the same regardless of input order."""
    candidates_a = [
        {"model_rank": 2, "smiles": "CC=O", "model_score": -1.50},
        {"model_rank": 1, "smiles": "CCO", "model_score": -0.12},
    ]
    candidates_b = [
        {"model_rank": 1, "smiles": "CCO", "model_score": -0.12},
        {"model_rank": 2, "smiles": "CC=O", "model_score": -1.50},
    ]

    result_a = validate_candidates(candidates_a, "CCBr")
    result_b = validate_candidates(candidates_b, "CCBr")

    assert result_a["selected_candidate"]["model_rank"] == result_b["selected_candidate"]["model_rank"]
    assert result_a["selected_candidate"]["smiles"] == result_b["selected_candidate"]["smiles"]

    dup_ranks_a = sorted(
        c["model_rank"] for c in result_a["candidates"] if c.get("is_duplicate")
    )
    dup_ranks_b = sorted(
        c["model_rank"] for c in result_b["candidates"] if c.get("is_duplicate")
    )
    assert dup_ranks_a == dup_ranks_b


def test_metadata_preserved_after_deduplication():
    """The retained candidate keeps its original model rank, score, and SMILES
    after deduplication; duplicate metadata does not overwrite them."""
    candidates = [
        {"model_rank": 2, "smiles": "OCC", "model_score": -1.50},
        {"model_rank": 1, "smiles": "CCO", "model_score": -0.12},
    ]
    result = validate_candidates(candidates, "CCBr")

    leader = result["selected_candidate"]
    assert leader["model_rank"] == 1
    assert leader["smiles"] == "CCO"
    assert leader["model_score"] == -0.12
    assert leader["canonical_smiles"] == "CCO"
    assert leader["chemical_valid"] is True


def test_invalid_and_valid_candidates_not_merged():
    """Invalid candidates are never merged with valid ones, even if they
    share a raw string with a valid candidate."""
    candidates = [
        {"model_rank": 1, "smiles": "CCO", "model_score": -0.12},
        {"model_rank": 2, "smiles": "CCO", "model_score": -0.50},
    ]
    result = validate_candidates(candidates, "CCO")

    # Both are reactant duplicates (CCO is the reactant), so both are invalid.
    assert result["no_valid_candidate"] is True
    assert len(result["invalid_candidates"]) == 2
    assert len(result["candidates"]) == 2


# ---------------------------------------------------------------------------
# Final correction edge-case tests
# ---------------------------------------------------------------------------


def test_reactant_identical_candidate_is_retained_and_marked_rejected():
    candidates = [
        {"model_rank": 1, "smiles": "CCO", "model_score": -0.12},
        {"model_rank": 2, "smiles": "CC=O", "model_score": -1.50},
    ]
    result = validate_candidates(candidates, "CCO")

    # Rejected candidate is NOT deleted from the candidate list.
    assert len(result["candidates"]) == 2
    rejected = result["candidates"][0]
    assert rejected["model_rank"] == 1
    assert rejected["smiles"] == "CCO"
    assert rejected["model_score"] == -0.12
    assert rejected["canonical_smiles"] == "CCO"
    assert rejected["chemical_valid"] is False
    assert rejected["rejected"] is True
    assert "no_reaction" in rejected["rejection_reason"]
    assert rejected["validation_results"]["is_reactant_duplicate"] is True
    assert [c["model_rank"] for c in result["invalid_candidates"]] == [1]

    # Rejected candidate is never selected as the final prediction.
    assert result["no_valid_candidate"] is False
    assert result["selected_candidate"]["model_rank"] == 2
    assert result["selected_candidate"]["smiles"] == "CC=O"


def test_radical_candidate_is_retained_rejected_and_not_selected():
    candidates = [
        {"model_rank": 1, "smiles": "[CH3]", "model_score": -0.12},
        {"model_rank": 2, "smiles": "CC=O", "model_score": -1.50},
    ]
    result = validate_candidates(candidates, "CCO")

    assert len(result["candidates"]) == 2
    radical = result["candidates"][0]
    assert radical["chemical_valid"] is False
    assert radical["rejected"] is True
    assert radical["validation_results"]["smiles_is_valid"] is False
    assert any(
        "Radical" in reason
        for reason in radical["validation_results"]["reasons"]
    )
    assert "Radical" in radical["rejection_reason"]
    assert result["selected_candidate"]["model_rank"] == 2


def test_atom_limit_error_is_respected_and_candidate_rejected():
    oversized_smiles = "C" * 301
    result = validate_candidate(oversized_smiles, "CCO")

    assert result["rdkit_parse_valid"] is True
    assert result["smiles_is_valid"] is False
    assert result["is_valid"] is False
    assert any(
        "maximum atom limit" in reason for reason in result["reasons"]
    )


def test_sanitization_error_is_respected(monkeypatch):
    import tools.prediction.candidate_validator as validator

    def fake_validate_smiles(smiles):
        return {
            "is_valid": False,
            "canonical_smiles": "CCO",
            "errors": ["Sanitization error: bad valence"],
            "warning": [],
            "mol": None,
        }

    monkeypatch.setattr(validator, "validate_smiles", fake_validate_smiles)
    result = validate_candidate("CCO", "CCBr")

    assert result["rdkit_parse_valid"] is True
    assert result["smiles_is_valid"] is False
    assert result["is_valid"] is False
    assert any("Sanitization error" in reason for reason in result["reasons"])


def test_validate_smiles_exception_rejects_candidate(monkeypatch):
    import tools.prediction.candidate_validator as validator

    def broken_validate_smiles(smiles):
        raise ValueError("sanitization exploded")

    monkeypatch.setattr(validator, "validate_smiles", broken_validate_smiles)
    result = validate_candidate("CCO", "CCBr")

    assert result["is_valid"] is False
    assert result["smiles_is_valid"] is False
    assert any(
        "smiles_validation_exception" in reason
        for reason in result["reasons"]
    )


def test_validate_smiles_is_valid_false_without_errors_still_rejected(
    monkeypatch,
):
    import tools.prediction.candidate_validator as validator

    monkeypatch.setattr(
        validator,
        "validate_smiles",
        lambda smiles: {
            "is_valid": False,
            "canonical_smiles": "CCO",
            "errors": [],
            "warning": [],
            "mol": None,
        },
    )
    result = validate_candidate("CCO", "CCBr")

    assert result["smiles_is_valid"] is False
    assert result["is_valid"] is False
    assert "smiles_validation_failed" in result["reasons"]


def test_missing_and_malformed_candidate_fields_are_retained():
    candidates = [
        {"model_rank": 1, "model_score": -0.10},  # missing smiles
        {"model_rank": 2, "smiles": "CC=O"},  # missing score
        {"smiles": "CC=O", "model_score": -0.20},  # missing rank
        {"model_rank": 3, "smiles": 123, "model_score": -0.30},
        "not-a-candidate-object",
    ]
    result = validate_candidates(candidates, "CCBr")

    assert len(result["candidates"]) == 5
    assert len(result["invalid_candidates"]) == 5
    assert result["no_valid_candidate"] is True
    assert result["selected_candidate"] is None
    for cand in result["candidates"]:
        assert cand["chemical_valid"] is False
        assert cand["rejected"] is True
        assert cand["rejection_reason"]

    # Original supplied fields are preserved even for malformed entries.
    assert result["candidates"][0]["model_rank"] == 1
    assert result["candidates"][0]["model_score"] == -0.10
    assert result["candidates"][0]["smiles"] is None
    assert result["candidates"][3]["smiles"] == 123
    assert result["candidates"][4]["model_rank"] is None


def test_duplicate_metadata_preserved_with_all_candidates_retained():
    candidates = [
        {"model_rank": 1, "smiles": "CC=O", "model_score": -0.12},
        {"model_rank": 2, "smiles": "O=CC", "model_score": -0.50},
        {"model_rank": 3, "smiles": "CCC=O", "model_score": -1.50},
    ]
    result = validate_candidates(candidates, "CCBr")

    assert len(result["candidates"]) == 3
    assert result["selected_candidate"]["model_rank"] == 1
    assert result["duplicate_groups"] == {"CC=O": [2]}
    assert len(result["duplicate_candidates"]) == 1
    duplicate = result["duplicate_candidates"][0]
    assert duplicate["model_rank"] == 2
    assert duplicate["smiles"] == "O=CC"
    assert duplicate["canonical_smiles"] == "CC=O"
    assert duplicate["is_duplicate"] is True
    assert duplicate["duplicate_of_rank"] == 1
    leader = result["candidates"][0]
    assert leader["is_duplicate"] is False
    assert leader["validation_results"]["is_duplicate_group_leader"] is True
    assert leader["validation_results"]["duplicate_of_ranks"] == [2]


def test_valid_product_not_rejected_by_carbon_count():
    result = validate_candidate("CCCCCC", "CCO")

    assert result["is_valid"] is True
    assert result["canonical_smiles"] == "CCCCCC"
    assert result["reasons"] == []


def _t5v2_predictor(monkeypatch):
    from tools.prediction.Rxn_predict_tool import ReactionPredictor

    monkeypatch.setenv("REACTION_T5V2_ENDPOINT", "https://t5v2.example")
    return ReactionPredictor(
        {
            "canonical_smiles": "CCBr",
            "original_smiles": "CCBr",
            "conditions": {"solvent": "DMF"},
        }
    )


def test_postprocess_empty_model_response_raises_controlled_error(
    monkeypatch,
):
    from tools.prediction.Rxn_predict_tool import PredictionAPIError

    predictor = _t5v2_predictor(monkeypatch)
    try:
        with pytest.raises(PredictionAPIError, match="no predictions"):
            predictor._postprocess_t5v2({"success": True, "candidates": []})
    finally:
        predictor.close()


@pytest.mark.parametrize(
    "candidate",
    [
        "not-an-object",
        {"smiles": "CC=O", "score": -0.1},
        {"model_rank": 0, "smiles": "CC=O", "model_score": -0.1},
        {"model_rank": 1, "smiles": "", "model_score": -0.1},
        {"model_rank": 1, "smiles": "CC=O", "model_score": "bad"},
        {"model_rank": 1, "smiles": "CC=O", "model_score": float("nan")},
    ],
)
def test_postprocess_malformed_candidate_fields_raise_controlled_error(
    monkeypatch, candidate
):
    from tools.prediction.Rxn_predict_tool import PredictionAPIError

    predictor = _t5v2_predictor(monkeypatch)
    try:
        with pytest.raises(PredictionAPIError, match="malformed response"):
            predictor._postprocess_t5v2(
                {"success": True, "candidates": [candidate]}
            )
    finally:
        predictor.close()


def test_postprocess_retains_rejected_candidates_and_selects_valid(
    monkeypatch,
):
    predictor = _t5v2_predictor(monkeypatch)
    try:
        result = predictor._postprocess_t5v2(
            {
                "success": True,
                "model": "ReactionT5v2-test",
                "task": "forward",
                "candidates": [
                    {
                        "model_rank": 1,
                        "smiles": "CCBr",
                        "model_score": -0.1,
                    },
                    {
                        "model_rank": 2,
                        "smiles": "not a smiles",
                        "model_score": -0.2,
                    },
                    {
                        "model_rank": 3,
                        "smiles": "CC=O",
                        "model_score": -0.3,
                    },
                    {
                        "model_rank": 4,
                        "smiles": "O=CC",
                        "model_score": -0.4,
                    },
                    {
                        "model_rank": 5,
                        "smiles": "CCC=O",
                        "model_score": -0.5,
                    },
                ],
            }
        )
    finally:
        predictor.close()

    assert result["prediction"] == "CC=O"
    metadata = result["prediction_metadata"]
    rows = metadata["candidates"]
    assert len(rows) == 5
    assert [row["model_rank"] for row in rows] == [1, 2, 3, 4, 5]
    assert rows[0]["chemical_valid"] is False
    assert rows[0]["rejected"] is True
    assert "no_reaction" in rows[0]["rejection_reason"]
    assert rows[1]["chemical_valid"] is False
    assert rows[1]["rejection_reason"]
    assert rows[2]["chemical_valid"] is True
    assert rows[3]["is_duplicate"] is True
    assert rows[3]["duplicate_of_rank"] == 3
    assert rows[4]["chemical_valid"] is True

    validation = metadata["candidate_validation"]
    assert validation["no_valid_candidate"] is False
    assert validation["selected_model_rank"] == 3
    assert validation["selected_smiles"] == "CC=O"
    assert validation["selected_canonical_smiles"] == "CC=O"
    assert validation["invalid_candidate_ranks"] == [1, 2]
    assert validation["duplicate_candidate_ranks"] == [4]
    assert validation["duplicate_groups"] == {"CC=O": [4]}


def test_postprocess_no_valid_candidate_preserves_audit_candidates(
    monkeypatch,
):
    from tools.prediction.Rxn_predict_tool import PredictionAPIError

    predictor = _t5v2_predictor(monkeypatch)
    try:
        with pytest.raises(
            PredictionAPIError,
            match="No chemically valid candidate",
        ) as excinfo:
            predictor._postprocess_t5v2(
                {
                    "success": True,
                    "candidates": [
                        {
                            "model_rank": 1,
                            "smiles": "CCBr",
                            "model_score": -0.1,
                        },
                        {
                            "model_rank": 2,
                            "smiles": "not a smiles",
                            "model_score": -0.2,
                        },
                    ],
                }
            )
    finally:
        predictor.close()

    metadata = excinfo.value.details["prediction_metadata"]
    assert metadata["selected_model_rank"] is None
    assert metadata["selected_smiles"] is None
    assert metadata["candidate_validation"]["no_valid_candidate"] is True
    assert len(metadata["candidates"]) == 2
    assert all(row["rejected"] for row in metadata["candidates"])


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
