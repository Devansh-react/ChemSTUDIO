"""Unit tests for extracting and validating LLM fallback products."""

from __future__ import annotations

from agents.predictor import _extract_product_smiles


def test_extracts_smiles_from_prose():
    product = _extract_product_smiles(
        "The product is acetaldehyde (CC=O).",
        "CCO",
        {"reagent": "PCC"},
        "Oxidation",
        None,
    )

    assert product == "CC=O"


def test_extracts_smiles_from_code_block():
    product = _extract_product_smiles(
        "```smiles\nCC=O\n```",
        "CCO",
        {"reagent": "PCC"},
        "Oxidation",
        None,
    )

    assert product == "CC=O"


def test_rejects_echoed_substrate():
    product = _extract_product_smiles(
        "CCO", "CCO", {}, "Oxidation", None
    )

    assert product is None


def test_rejects_product_that_exceeds_carbon_budget():
    product = _extract_product_smiles(
        "COc1ccc(O)cc1", "CCO", {}, "Oxidation", None
    )

    assert product is None


def test_rejects_invalid_smiles():
    product = _extract_product_smiles(
        "not a smiles", "CCO", {}, "Oxidation", None
    )

    assert product is None
