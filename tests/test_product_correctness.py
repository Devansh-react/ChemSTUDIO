"""Tests for evidence-based product correctness classification."""

from __future__ import annotations

from agents.verifier import verifier_agent
from tools.verification.product_correctness import (
    classify_product_correctness,
    compare_reference_products,
)


def _trusted_reference(smiles: str) -> dict:
    return {
        "product_smiles": smiles,
        "source": "tests/golden_dataset/reactions.json",
        "document_id": "golden-dataset",
        "page": 4,
        "trusted": True,
        "reaction_specific": True,
        "product_explicit": True,
    }


def test_matching_reference_is_correct_after_rdkit_normalization():
    result = classify_product_correctness(
        {"reference_evidence": [_trusted_reference("O=CC")]},
        predicted_smiles="CC=O",
        structural_validation_status="PASS",
    )

    assert result["correctness_label"] == "CORRECT"
    assert result["reference_match"] == "MATCH"
    assert result["evidence_confidence"] == "trusted"


def test_disconnected_component_order_is_normalized_without_stripping_salts():
    assert compare_reference_products("[Na+].Cl", "Cl.[Na+]")["reference_match"] == "MATCH"
    assert compare_reference_products("CCO", "CCO.[Na+]")["reference_match"] == "MISMATCH"


def test_stereochemical_mismatch_is_not_silently_removed():
    result = compare_reference_products("C[C@H](O)F", "C[C@@H](O)F")
    assert result["reference_match"] == "MISMATCH"


def test_mismatch_with_trusted_reference_is_incorrect():
    result = classify_product_correctness(
        {"reference_evidence": [_trusted_reference("CCBr")]},
        predicted_smiles="CC=O",
        structural_validation_status="PASS",
    )

    assert result["correctness_label"] == "INCORRECT"
    assert result["reference_match"] == "MISMATCH"
    assert result["structural_validation_status"] == "PASS"


def test_invalid_structure_is_incorrect_and_skips_reference_comparison():
    result = classify_product_correctness(
        {"reference_evidence": [_trusted_reference("CC=O")]},
        predicted_smiles="not a smiles",
        structural_validation_status="FAIL",
        structural_validation_reason="The predicted product failed SMILES/RDKit validation.",
    )

    assert result["correctness_label"] == "INCORRECT"
    assert result["structural_validation_status"] == "FAIL"
    assert result["reference_match"] == "UNKNOWN"


def test_missing_or_untrusted_reference_is_uncertain():
    result = classify_product_correctness(
        {
            "reference_evidence": [{
                "product_smiles": "CC=O",
                "source": "untrusted-literature-chunk",
                "trusted": False,
                "reaction_specific": True,
                "product_explicit": True,
            }]
        },
        predicted_smiles="CC=O",
        structural_validation_status="PASS",
    )

    assert result["correctness_label"] == "UNCERTAIN"
    assert result["reference_available"] is False
    assert result["uncertainty_reason"] == "no_trusted_reference"


def test_conflicting_trusted_references_are_uncertain():
    result = classify_product_correctness(
        {
            "reference_evidence": [
                _trusted_reference("CC=O"),
                {**_trusted_reference("CCBr"), "page": 6},
            ]
        },
        predicted_smiles="CC=O",
        structural_validation_status="PASS",
    )

    assert result["correctness_label"] == "UNCERTAIN"
    assert result["uncertainty_reason"] == "conflicting_trusted_references"


def test_rxn003_structurally_valid_wrong_product_is_incorrect():
    # Existing trusted golden fixture: the historical model output was valid
    # but lacked the reported bromine substituent.
    predicted = "Cn1c(=O)c2[nH]c(-c3ccccc3)nc2n(C)c1=O"
    reference = "Cn1c(=O)c2[nH]c(Br)nc2n(C)c1=O"
    result = classify_product_correctness(
        {"reference_evidence": [_trusted_reference(reference)]},
        predicted_smiles=predicted,
        structural_validation_status="PASS",
    )

    assert result["correctness_label"] == "INCORRECT"
    assert result["reference_match"] == "MISMATCH"


def test_verifier_exposes_correctness_separately_from_legacy_verified_status():
    predicted = "Cn1c(=O)c2[nH]c(-c3ccccc3)nc2n(C)c1=O"
    reference = "Cn1c(=O)c2[nH]c(Br)nc2n(C)c1=O"
    canonical = compare_reference_products(predicted, predicted)["predicted_normalized"]
    candidate = {
        "model_rank": 1,
        "smiles": predicted,
        "model_score": -0.1,
        "canonical_smiles": canonical,
        "chemical_valid": True,
        "rejected": False,
        "rejection_reason": None,
        "is_duplicate": False,
        "duplicate_of_rank": None,
        "validation_results": {
            "is_valid": True,
            "smiles_is_valid": True,
            "rdkit_parse_valid": True,
            "canonicalization_valid": True,
            "is_reactant_duplicate": False,
            "is_empty": False,
            "is_malformed": False,
            "canonical_smiles": canonical,
            "reasons": [],
        },
    }
    metadata = {
        "model": "ReactionT5v2-test",
        "selected_model_rank": 1,
        "selected_smiles": predicted,
        "selected_canonical_smiles": canonical,
        "candidates": [candidate],
        "candidate_validation": {
            "no_valid_candidate": False,
            "selected_model_rank": 1,
            "selected_smiles": predicted,
            "selected_canonical_smiles": canonical,
        },
    }
    result = verifier_agent({
        "prediction": predicted,
        "prediction_metadata": metadata,
        "product_ranking": {
            "candidates": [{**candidate, "rank_position": 1}],
        },
        "reference_evidence": [_trusted_reference(reference)],
        "warnings": [],
        "mechanism": None,
        "retrieved_context": [],
    })

    assert result["validation_results"]["product_validation"] is True
    assert result["verification_status"] == "verified"
    assert result["correctness_result"]["correctness_label"] == "INCORRECT"
