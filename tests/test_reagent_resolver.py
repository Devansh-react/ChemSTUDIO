"""Unit tests for reagent-name resolution and model-input enrichment."""

from __future__ import annotations

import pytest

from tools.chemistry import reagent_resolver
from tools.chemistry.reagent_resolver import (
    build_model_reactants,
    collect_reagent_smiles,
    resolve_reagent_smiles,
)


def test_reagent_abbreviation_wins_over_valid_smiles():
    # "PCC" and "NBS" are themselves parseable SMILES (C-C-P, N-B-S); the
    # reagent table must take precedence over SMILES auto-detection.
    pcc = resolve_reagent_smiles("PCC")

    assert pcc is not None
    assert "Cr" in pcc
    assert resolve_reagent_smiles("pyridinium chlorochromate") == pcc
    assert "Br" in resolve_reagent_smiles("NBS")


def test_formula_aliases_resolve():
    assert resolve_reagent_smiles("NaBH4") == "[BH4-].[Na+]"
    assert "Mn" in resolve_reagent_smiles("KMnO4")


def test_smiles_passes_through():
    resolved = resolve_reagent_smiles("[O-][Mn](=O)(=O)=O.[K+]")

    assert resolved is not None
    assert "Mn" in resolved


def test_unknown_name_uses_pubchem_fallback(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        reagent_resolver, "_pubchem_lookup", lambda name: None
    )

    assert resolve_reagent_smiles("made-up-reagent-xyz-123") is None


def test_collect_reagents_supports_lists_and_plural_field():
    resolved = collect_reagent_smiles({"reagents": ["PCC", "NaCN"]})

    assert len(resolved) == 2
    assert any("Cr" in smiles for smiles in resolved)
    assert any("[C-]#N" in smiles for smiles in resolved)


def test_build_model_reactants_appends_reagents_but_not_solvents():
    reactants = build_model_reactants(
        "CCO", {"reagent": "PCC", "solvent": "DCM"}
    )

    assert reactants.startswith("CCO.")
    assert "Cr" in reactants
    assert "ClCCl" not in reactants


def test_build_model_reactants_deduplicates_existing_fragments():
    reactants = build_model_reactants(
        "CCO.CC#N", {"reagent": "acetonitrile"}
    )

    assert reactants == "CCO.CC#N"


def test_solvent_only_conditions_do_not_change_reactants():
    assert build_model_reactants("CCO", {"solvent": "DMF"}) == "CCO"
