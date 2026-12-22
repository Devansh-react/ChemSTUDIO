"""Candidate-level chemical validation for ReactionT5v2 predictions.

Validates individual product candidates returned by the ReactionT5v2 model,
canonicalizes them with RDKit, detects duplicate canonical products, and
selects the best chemically valid candidate. No arbitrary carbon-count,
atom-count, or mechanism-based rejection rules are introduced beyond the
existing RDKit validation utilities.
"""

from __future__ import annotations

from typing import Any

from tools.chemistry.RDKit_tool import validate_smiles


def _canonical_fragment(smiles: str) -> str | None:
    """Return canonical isomeric SMILES for a single fragment, or None."""
    from rdkit import Chem

    mol = Chem.MolFromSmiles(smiles or "")
    if mol is None:
        return None
    return Chem.MolToSmiles(mol, isomericSmiles=True)


def _reactant_fragments(reactant_smiles: str) -> list[str]:
    """Return canonical SMILES for each reactant fragment.

    Handles dot-separated multi-fragment reactant strings correctly.
    """
    fragments: list[str] = []
    for fragment in (reactant_smiles or "").split("."):
        canonical = _canonical_fragment(fragment.strip())
        if canonical:
            fragments.append(canonical)
    return fragments


def validate_candidate(
    product_smiles: str,
    reactant_smiles: str,
) -> dict[str, Any]:
    """Validate a single product candidate using RDKit.

    Performs SMILES parsing, canonicalization, sanitization, and reactant
    duplicate detection. Does not introduce carbon-count, atom-count, or
    mechanism-based rejection rules.

    Returns a dict with keys:
        rdkit_parse_valid, canonicalization_valid, is_empty,
        is_reactant_duplicate, canonical_smiles, reasons
    """
    result: dict[str, Any] = {
        "rdkit_parse_valid": False,
        "canonicalization_valid": False,
        "is_empty": False,
        "is_reactant_duplicate": False,
        "canonical_smiles": None,
        "reasons": [],
    }

    if not product_smiles or not product_smiles.strip():
        result["is_empty"] = True
        result["reasons"].append("empty_smiles")
        return result

    # Reuse existing RDKit validation utility for parsing, sanitization,
    # and canonicalization.
    smiles_validation = validate_smiles(product_smiles)

    if not smiles_validation.get("canonical_smiles"):
        # Parsing failed; collect any reported errors.
        result["reasons"].extend(
            smiles_validation.get("errors", []) or ["invalid_smiles"]
        )
        return result

    result["rdkit_parse_valid"] = True
    canonical = smiles_validation["canonical_smiles"]
    result["canonical_smiles"] = canonical
    result["canonicalization_valid"] = True

    # Collect non-empty error reasons from the existing validator, skipping
    # the empty/invalid syntax messages already handled above.
    for error in smiles_validation.get("errors", []):
        if error and error not in (
            "Empty SMILES string.",
            "Invalid SMILES syntax.",
        ):
            result["reasons"].append(error)

    # Reactant/product comparison: reject if product matches any reactant
    # fragment. This is not a carbon-count or mechanism-based rule.
    reactant_fragments = _reactant_fragments(reactant_smiles)
    if canonical in reactant_fragments:
        result["is_reactant_duplicate"] = True
        result["reasons"].append(
            f"no_reaction: product matches reactant {canonical}"
        )

    return result


def _enhance_candidate(
    candidate: dict[str, Any],
    validation: dict[str, Any],
) -> dict[str, Any]:
    """Merge validation results into a candidate dict.

    Preserves original model rank, raw score, and original SMILES. Adds
    canonical SMILES, chemical validity flag, validation details, and
    duplicate bookkeeping fields.
    """
    return {
        "model_rank": candidate.get("model_rank"),
        "smiles": candidate.get("smiles"),
        "model_score": candidate.get("model_score"),
        "canonical_smiles": validation.get("canonical_smiles"),
        "chemical_valid": bool(
            validation.get("rdkit_parse_valid")
            and validation.get("canonicalization_valid")
            and not validation.get("is_empty")
            and not validation.get("is_reactant_duplicate")
        ),
        "validation_results": validation,
        "is_duplicate": False,
        "duplicate_of_rank": None,
    }


def validate_candidates(
    candidates: list[dict[str, Any]],
    reactants: str,
) -> dict[str, Any]:
    """Validate and deduplicate a list of candidate products.

    Parameters
    ----------
    candidates : list of dict
        Each dict must contain ``model_rank``, ``smiles``, and ``model_score``.
    reactants : str
        Dot-separated reactant SMILES string used for duplicate detection.

    Returns
    -------
    dict with keys:
        candidates : list of enhanced candidate dicts (preserving input order)
        selected_candidate : dict | None  (lowest-rank valid non-duplicate)
        valid_candidates : list of dict  (chemically valid, non-duplicate)
        invalid_candidates : list of dict  (failed validation)
        duplicate_groups : dict  {canonical_smiles: [duplicate_ranks]}
        no_valid_candidate : bool
    """
    # Step 1: Validate each candidate independently.
    enhanced: list[dict[str, Any]] = []
    for candidate in candidates:
        validation = validate_candidate(
            candidate.get("smiles", ""),
            reactants,
        )
        enhanced.append(_enhance_candidate(candidate, validation))

    # Step 2: Deduplicate valid candidates by canonical SMILES.
    # Keep the lowest model_rank for each canonical SMILES.
    canonical_to_best: dict[str, dict[str, Any]] = {}
    duplicate_groups: dict[str, list[int]] = {}

    for cand in enhanced:
        canonical = cand.get("canonical_smiles")
        if not canonical or not cand.get("chemical_valid"):
            continue

        if canonical not in canonical_to_best:
            canonical_to_best[canonical] = cand
        else:
            existing = canonical_to_best[canonical]
            existing_rank = existing.get("model_rank") or 0
            new_rank = cand.get("model_rank") or 0
            if new_rank < existing_rank:
                # New candidate has lower rank; it becomes the best.
                # The old best becomes a duplicate of the new one.
                old_best = canonical_to_best[canonical]
                old_best["is_duplicate"] = True
                old_best["duplicate_of_rank"] = cand.get("model_rank")
                old_rank = old_best.get("model_rank")
                duplicate_groups.setdefault(canonical, []).append(old_rank)
                canonical_to_best[canonical] = cand
                cand["is_duplicate"] = False
                cand["duplicate_of_rank"] = None
            else:
                # New candidate is a duplicate of the existing best.
                cand["is_duplicate"] = True
                cand["duplicate_of_rank"] = existing.get("model_rank")
                duplicate_groups.setdefault(canonical, []).append(
                    cand.get("model_rank")
                )

    # Step 3: Classify candidates.
    valid_candidates: list[dict[str, Any]] = []
    invalid_candidates: list[dict[str, Any]] = []

    for cand in enhanced:
        if cand.get("chemical_valid") and not cand.get("is_duplicate"):
            valid_candidates.append(cand)
        elif not cand.get("chemical_valid"):
            invalid_candidates.append(cand)

    # Step 4: Select the lowest-rank valid non-duplicate candidate.
    selected_candidate: dict[str, Any] | None = None
    if valid_candidates:
        selected_candidate = min(
            valid_candidates, key=lambda c: c.get("model_rank") or 0
        )

    # Step 5: Record duplicate ranks on the retained candidate.
    for canonical, duplicate_ranks in duplicate_groups.items():
        best = canonical_to_best.get(canonical)
        if best:
            best["validation_results"]["duplicate_of_ranks"] = (
                duplicate_ranks
            )
            best["validation_results"][
                "is_duplicate_group_leader"
            ] = True

    no_valid_candidate = selected_candidate is None

    return {
        "candidates": enhanced,
        "selected_candidate": selected_candidate,
        "valid_candidates": valid_candidates,
        "invalid_candidates": invalid_candidates,
        "duplicate_groups": duplicate_groups,
        "no_valid_candidate": no_valid_candidate,
    }
