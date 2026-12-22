"""Verifier tests for ReactionT5v2 candidate metadata consistency."""

from __future__ import annotations

import copy

import pytest

import agents.verifier as verifier


def _validation_result(canonical: str, valid: bool = True) -> dict:
    return {
        "rdkit_parse_valid": True,
        "canonicalization_valid": True,
        "smiles_is_valid": valid,
        "is_empty": False,
        "is_malformed": False,
        "is_reactant_duplicate": False,
        "is_valid": valid,
        "canonical_smiles": canonical,
        "reasons": [] if valid else ["invalid_candidate"],
        "metadata_valid": True,
    }


def _candidate(
    rank: int = 1,
    smiles: str = "CC=O",
    canonical: str = "CC=O",
    *,
    valid: bool = True,
    rejected: bool = False,
    duplicate: bool = False,
) -> dict:
    return {
        "model_rank": rank,
        "smiles": smiles,
        "model_score": -0.25,
        "canonical_smiles": canonical,
        "chemical_valid": valid,
        "rejected": rejected or not valid,
        "rejection_reason": None if valid and not rejected else "rejected",
        "validation_results": _validation_result(canonical, valid),
        "is_duplicate": duplicate,
        "duplicate_of_rank": None,
    }


def _metadata(candidate: dict | None = None) -> dict:
    candidate = candidate or _candidate()
    return {
        "model": "ReactionT5v2-test",
        "version": "test",
        "selected_model_rank": candidate["model_rank"],
        "selected_smiles": candidate["smiles"],
        "selected_canonical_smiles": candidate["canonical_smiles"],
        "candidates": [candidate],
        "candidate_validation": {
            "no_valid_candidate": False,
            "selected_model_rank": candidate["model_rank"],
            "selected_smiles": candidate["smiles"],
            "selected_canonical_smiles": candidate["canonical_smiles"],
            "duplicate_groups": {},
        },
    }


def _state(metadata: dict | None, prediction: str = "CC=O") -> dict:
    return {
        "prediction": prediction,
        "prediction_metadata": metadata,
        "canonical_smiles": "CCBr",
        "smiles": "CCBr",
        "conditions": {},
        "mechanism": None,
        "confidence": None,
        "warnings": [],
    }


@pytest.fixture(autouse=True)
def _mock_auxiliary_verifiers(monkeypatch):
    monkeypatch.setattr(
        verifier, "verify_prediction_with_context", lambda *a, **k: 1.0
    )
    monkeypatch.setattr(
        verifier, "validate_mechanism", lambda *a, **k: 1.0
    )


def test_verifier_accepts_valid_selected_candidate():
    result = verifier.verifier_agent(_state(_metadata()))

    assert result["validation_results"]["product_validation"] is True
    assert not any(
        "Product validation failed" in warning
        for warning in result["warnings"]
    )


def test_verifier_rejects_selected_candidate_missing_from_metadata():
    metadata = _metadata()
    metadata["candidates"] = [_candidate(rank=2, smiles="CCC=O", canonical="CCC=O")]
    metadata["candidate_validation"]["selected_model_rank"] = 1
    metadata["selected_model_rank"] = 1

    result = verifier.verifier_agent(_state(metadata))

    assert result["validation_results"]["product_validation"] is False
    assert any(
        "selected candidate is absent" in warning
        for warning in result["warnings"]
    )


def test_verifier_rejects_invalid_selected_candidate():
    candidate = _candidate(valid=False)
    metadata = _metadata(candidate)

    result = verifier.verifier_agent(_state(metadata))

    assert result["validation_results"]["product_validation"] is False


def test_verifier_rejects_rejected_selected_candidate():
    candidate = _candidate()
    candidate["rejected"] = True
    candidate["rejection_reason"] = "no_reaction: product matches reactant CCO"
    metadata = _metadata(candidate)

    result = verifier.verifier_agent(_state(metadata))

    assert result["validation_results"]["product_validation"] is False


def test_verifier_rejects_duplicate_selected_candidate():
    candidate = _candidate(duplicate=True)
    metadata = _metadata(candidate)

    result = verifier.verifier_agent(_state(metadata))

    assert result["validation_results"]["product_validation"] is False


def test_verifier_rejects_canonical_mismatch():
    candidate = _candidate(smiles="CC=O", canonical="CCC=O")
    metadata = _metadata(candidate)

    result = verifier.verifier_agent(_state(metadata, prediction="CC=O"))

    assert result["validation_results"]["product_validation"] is False
    assert any(
        "canonical SMILES does not match" in warning
        for warning in result["warnings"]
    )


def test_verifier_rejects_candidate_smiles_not_matching_prediction():
    candidate = _candidate(smiles="O=CC", canonical="CC=O")
    metadata = _metadata(candidate)

    result = verifier.verifier_agent(_state(metadata, prediction="CC=O"))

    assert result["validation_results"]["product_validation"] is False


def test_verifier_rejects_missing_structural_validation_details():
    candidate = _candidate()
    candidate["validation_results"] = {}
    metadata = _metadata(candidate)

    result = verifier.verifier_agent(_state(metadata))

    assert result["validation_results"]["product_validation"] is False


def test_verifier_rejects_malformed_selected_rank():
    metadata = _metadata()
    metadata["candidate_validation"]["selected_model_rank"] = None
    metadata["selected_model_rank"] = None

    result = verifier.verifier_agent(_state(metadata))

    assert result["validation_results"]["product_validation"] is False


def test_verifier_rejects_missing_candidate_validation_metadata():
    metadata = {
        "model": "ReactionT5v2-test",
        "candidates": [_candidate()],
    }

    result = verifier.verifier_agent(_state(metadata))

    assert result["validation_results"]["product_validation"] is False


def test_verifier_rejects_missing_prediction_metadata():
    result = verifier.verifier_agent(_state(None))

    assert result["validation_results"]["product_validation"] is False
    assert any(
        "Product validation failed" in warning
        for warning in result["warnings"]
    )


def test_verifier_rejects_invalid_prediction_smiles():
    metadata = _metadata()
    result = verifier.verifier_agent(
        _state(metadata, prediction="not a smiles")
    )

    assert result["validation_results"]["product_validation"] is False


def test_verifier_legacy_metadata_falls_back_to_smiles_validation():
    metadata = {"model": "legacy-model", "version": "1.0"}
    valid = verifier.verifier_agent(_state(metadata, prediction="CC=O"))
    invalid = verifier.verifier_agent(
        _state(copy.deepcopy(metadata), prediction="not a smiles")
    )

    assert valid["validation_results"]["product_validation"] is True
    assert invalid["validation_results"]["product_validation"] is False


def test_verifier_legacy_metadata_without_model_marker_rejected():
    metadata = {"version": "1.0"}
    result = verifier.verifier_agent(_state(metadata, prediction="CC=O"))

    assert result["validation_results"]["product_validation"] is False


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("rejected", None),
        ("is_duplicate", None),
        ("duplicate_of_rank", 1),
    ],
)
def test_verifier_rejects_missing_or_inconsistent_candidate_state_flags(
    field, value
):
    candidate = _candidate()
    candidate[field] = value
    metadata = _metadata(candidate)

    result = verifier.verifier_agent(_state(metadata))

    assert result["validation_results"]["product_validation"] is False


def test_verifier_rejects_inconsistent_top_level_selected_rank():
    metadata = _metadata()
    metadata["selected_model_rank"] = 2

    result = verifier.verifier_agent(_state(metadata))

    assert result["validation_results"]["product_validation"] is False


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("selected_smiles", None),
        ("selected_canonical_smiles", None),
        ("selected_smiles", "CCC=O"),
        ("selected_canonical_smiles", "CCC=O"),
    ],
)
def test_verifier_requires_selected_summary_metadata(field, value):
    metadata = _metadata()
    metadata["candidate_validation"][field] = value

    result = verifier.verifier_agent(_state(metadata))

    assert result["validation_results"]["product_validation"] is False


def test_verifier_requires_structural_canonical_consistency():
    candidate = _candidate()
    candidate["validation_results"]["canonical_smiles"] = "CCC=O"
    metadata = _metadata(candidate)

    result = verifier.verifier_agent(_state(metadata))

    assert result["validation_results"]["product_validation"] is False
