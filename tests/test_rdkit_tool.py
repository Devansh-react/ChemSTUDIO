"""Unit tests for the RDKit validation/canonicalization tool."""

from __future__ import annotations

import pytest

from tools.chemistry.RDKit_tool import (
    MAX_ATOMS,
    validate_reaction_product,
    validate_smiles,
)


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


def test_plausible_oxidation_product_passes():
    result = validate_reaction_product(
        "CCO", "CC=O", {"reagent": "PCC"}, "Oxidation"
    )

    assert result["is_valid"] is True
    assert result["carbon_allowance"] == 0


def test_no_reaction_product_is_rejected():
    result = validate_reaction_product("CCO", "CCO", {}, "Oxidation")

    assert result["is_valid"] is False
    assert any("no_reaction" in reason for reason in result["reasons"])


def test_reagent_carbon_skeleton_cannot_inflate_product():
    # PCC contributes five pyridine carbons to the model input; the product
    # budget must still be based on the C2 substrate skeleton.
    result = validate_reaction_product(
        "CCO", "COc1ccc(O)cc1", {"reagent": "PCC"}, "Oxidation"
    )

    assert result["is_valid"] is False
    assert any(
        "carbon_count_exceeded" in reason for reason in result["reasons"]
    )


def test_substitution_with_nucleophile_passes():
    result = validate_reaction_product(
        "CCBr.[Na+].[C-]#N", "CCC#N", {}, "SN2"
    )

    assert result["is_valid"] is True


def test_product_with_unavailable_element_is_rejected():
    result = validate_reaction_product("CCO", "CC=N", {}, "Oxidation")

    assert result["is_valid"] is False
    assert any(
        "atom_count_exceeded" in reason for reason in result["reasons"]
    )


def test_invalid_product_smiles_is_rejected():
    result = validate_reaction_product("CCO", "not a smiles", {}, "Oxidation")

    assert result["is_valid"] is False
    assert result["reasons"] == ["invalid_product_smiles"]


def test_mechanism_carbon_allowance_is_applied():
    added_carbon = validate_reaction_product(
        "CCO", "CCC=O", {}, "Oxidation"
    )
    allowed_for_substitution = validate_reaction_product(
        "CCO", "CCC=O", {}, "SN2"
    )

    assert added_carbon["is_valid"] is False
    assert allowed_for_substitution["is_valid"] is True
