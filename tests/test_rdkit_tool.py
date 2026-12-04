"""Unit tests for the RDKit validation/canonicalization tool."""

from __future__ import annotations

import pytest

from tools.chemistry.RDKit_tool import MAX_ATOMS, validate_smiles


@pytest.mark.parametrize(
    ("smiles", "canonical"),
    [
        ("CCO", "CCO"),
        ("OCC", "CCO"),
        ("CC(=O)O", "CC(=O)O"),
        ("c1ccccc1", "c1ccccc1"),
        ("C[N+](C)(C)C", "C[N+](C)(C)C"),
    ],
)
def test_valid_smiles_is_canonicalized(smiles: str, canonical: str):
    result = validate_smiles(smiles)

    assert result["is_valid"] is True
    assert result["canonical_smiles"] == canonical
    assert result["errors"] == []
    assert result["mol"] is not None


def test_multi_fragment_reaction_input_is_valid():
    result = validate_smiles("CCBr.[Na+].[C-]#N")

    assert result["is_valid"] is True
    assert result["canonical_smiles"] is not None


@pytest.mark.parametrize(
    "smiles",
    [
        "not a smiles",
        "C1CC",
        "CC(",
        "Xx",
        "",
        "[CH3]",
    ],
)
def test_invalid_smiles_is_rejected(smiles: str):
    result = validate_smiles(smiles)

    assert result["is_valid"] is False
    assert result["errors"]


def test_un_kekulizable_aromatic_ring_is_rejected():
    # This is the exact malformed product returned by the deployed model in
    # manual end-to-end testing; the verifier must reject it.
    result = validate_smiles("CCn1nc(C)n1")

    assert result["is_valid"] is False
    assert result["mol"] is None


def test_radical_species_reports_radical_error():
    result = validate_smiles("[CH3]")

    assert result["is_valid"] is False
    assert any("Radical" in error for error in result["errors"])


def test_atom_limit_is_enforced():
    too_large = "C" * (MAX_ATOMS + 1)
    result = validate_smiles(too_large)

    assert result["is_valid"] is False
    assert any("maximum atom limit" in error for error in result["errors"])


def test_fragment_info_is_reported_as_warning_not_error():
    result = validate_smiles("CCBr.[Na+].[C-]#N")

    assert result["is_valid"] is True
    assert any("FragmentValidation" in warning for warning in result["warning"])
