"""Candidate-level chemical validation for ReactionT5v2 predictions.

Validates individual product candidates returned by the ReactionT5v2 model,
canonicalizes them with RDKit, detects duplicate canonical products, and
selects the best chemically valid candidate. No arbitrary carbon-count,
atom-count, or mechanism-based rejection rules are introduced beyond the
existing RDKit validation utilities.

Every generated candidate is retained in the audit output, including
malformed, chemically invalid, reactant-identical, and duplicate candidates.
Invalid or rejected candidates are never eligible for selection.
"""

from __future__ import annotations

import math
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
    if not isinstance(reactant_smiles, str):
        return []
    fragments: list[str] = []
    for fragment in reactant_smiles.split("."):
        canonical = _canonical_fragment(fragment.strip())
        if canonical:
            fragments.append(canonical)
    return fragments


def validate_candidate(
    product_smiles: Any,
    reactant_smiles: str,
) -> dict[str, Any]:
    """Validate a single product candidate using RDKit.

    Performs SMILES parsing, canonicalization, sanitization, and reactant
    duplicate detection. The ``is_valid`` flag returned by ``validate_smiles``
    is authoritative: radical species, atom-limit violations, sanitization
    failures, and other RDKit-reported errors make a candidate invalid even
    when a canonical SMILES could be generated.

    Returns a dict with keys:
        rdkit_parse_valid, canonicalization_valid, smiles_is_valid,
        is_empty, is_malformed, is_reactant_duplicate, is_valid,
        canonical_smiles, reasons
    """
    result: dict[str, Any] = {
        "rdkit_parse_valid": False,
        "canonicalization_valid": False,
        "smiles_is_valid": False,
        "is_empty": False,
        "is_malformed": False,
        "is_reactant_duplicate": False,
        "is_valid": False,
        "canonical_smiles": None,
        "reasons": [],
    }

    if product_smiles is None:
        result["is_malformed"] = True
        result["reasons"].append("missing_smiles")
        return result

    if not isinstance(product_smiles, str):
        result["is_malformed"] = True
        result["reasons"].append(
            "malformed_smiles: expected a SMILES string"
        )
        return result

    if not product_smiles.strip():
        result["is_empty"] = True
        result["reasons"].append("empty_smiles")
        return result

    # Reuse the existing RDKit validation utility for parsing, sanitization,
    # error reporting, and canonicalization.
    try:
        smiles_validation = validate_smiles(product_smiles)
    except Exception as error:  # pragma: no cover - defensive boundary
        result["reasons"].append(
            f"smiles_validation_exception: {type(error).__name__}"
        )
        return result

    if not isinstance(smiles_validation, dict):
        result["reasons"].append("smiles_validation_failed")
        return result

    reported_errors = [
        str(error).strip()
        for error in (smiles_validation.get("errors") or [])
        if str(error).strip()
    ]
    smiles_is_valid = bool(smiles_validation.get("is_valid"))
    result["smiles_is_valid"] = smiles_is_valid

    canonical = smiles_validation.get("canonical_smiles")
    if not canonical:
        # Parsing failed; collect any reported errors.
        result["reasons"].extend(reported_errors or ["invalid_smiles"])
        return result

    result["rdkit_parse_valid"] = True
    result["canonicalization_valid"] = True
    result["canonical_smiles"] = canonical

    # Preserve every error reported by the shared validator (radicals,
    # atom-limit, sanitization, MolStandardize errors, etc.).
    for error in reported_errors:
        if error not in result["reasons"]:
            result["reasons"].append(error)

    if not smiles_is_valid and not result["reasons"]:
        result["reasons"].append("smiles_validation_failed")

    # Reactant/product comparison: reject if product matches any reactant
    # fragment. This is not a carbon-count or mechanism-based rule.
    reactant_fragments = _reactant_fragments(reactant_smiles)
    if canonical in reactant_fragments:
        result["is_reactant_duplicate"] = True
        result["reasons"].append(
            f"no_reaction: product matches reactant {canonical}"
        )

    result["is_valid"] = bool(
        result["rdkit_parse_valid"]
        and result["canonicalization_valid"]
        and result["smiles_is_valid"]
        and not result["is_empty"]
        and not result["is_malformed"]
        and not result["is_reactant_duplicate"]
        and not result["reasons"]
    )

    return result


def _field_reasons(candidate: Any) -> list[str]:
    """Return structural metadata errors for a raw model candidate."""
    reasons: list[str] = []
    if not isinstance(candidate, dict):
        return ["malformed_candidate: expected an object"]

    if "model_rank" not in candidate:
        reasons.append("missing_model_rank")
    else:
        rank = candidate.get("model_rank")
        if isinstance(rank, bool) or not isinstance(rank, int) or rank < 1:
            reasons.append("malformed_model_rank: expected a positive integer")

    if "smiles" not in candidate or candidate.get("smiles") is None:
        reasons.append("missing_smiles")

    if "model_score" not in candidate:
        reasons.append("missing_model_score")
    else:
        score = candidate.get("model_score")
        if isinstance(score, bool) or not isinstance(score, (int, float)):
            reasons.append(
                "malformed_model_score: expected a finite number"
            )
        else:
            try:
                finite = math.isfinite(float(score))
            except (OverflowError, TypeError, ValueError):
                finite = False
            if not finite:
                reasons.append(
                    "malformed_model_score: expected a finite number"
                )

    return reasons


def _enhance_candidate(
    candidate: Any,
    validation: dict[str, Any],
    field_reasons: list[str] | None = None,
) -> dict[str, Any]:
    """Merge validation results into a candidate dict.

    Preserves original model rank, raw score, and original SMILES exactly as
    returned by the model. Adds canonical SMILES, chemical validity flag,
    rejection reason, validation details, and duplicate bookkeeping fields.
    """
    original = candidate if isinstance(candidate, dict) else {}
    field_reasons = field_reasons or []
    merged_validation = dict(validation)
    reasons = list(merged_validation.get("reasons") or [])
    for reason in field_reasons:
        if reason not in reasons:
            reasons.append(reason)
    merged_validation["reasons"] = reasons
    merged_validation["metadata_valid"] = not bool(field_reasons)
    merged_validation["is_valid"] = bool(
        merged_validation.get("is_valid") and not field_reasons
    )

    chemical_valid = bool(merged_validation["is_valid"])
    rejection_reason: str | None = None
    if not chemical_valid:
        rejection_reason = (
            "; ".join(reasons) if reasons else "candidate_rejected"
        )

    return {
        "model_rank": original.get("model_rank"),
        "smiles": original.get("smiles"),
        "model_score": original.get("model_score"),
        "canonical_smiles": merged_validation.get("canonical_smiles"),
        "chemical_valid": chemical_valid,
        "rejected": not chemical_valid,
        "rejection_reason": rejection_reason,
        "validation_results": merged_validation,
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
        Each dict is expected to contain ``model_rank``, ``smiles``, and
        ``model_score``. Every supplied candidate is retained, even when it
        is malformed, chemically invalid, a reactant duplicate, or a duplicate.
    reactants : str
        Dot-separated reactant SMILES string used for duplicate detection.

    Returns
    -------
    dict with keys:
        candidates : list of enhanced candidate dicts (preserving input order)
        selected_candidate : dict | None  (lowest-rank valid non-duplicate)
        valid_candidates : list of dict  (chemically valid, non-duplicate)
        invalid_candidates : list of dict  (failed validation)
        duplicate_candidates : list of dict  (valid duplicates)
        duplicate_groups : dict  {canonical_smiles: [duplicate_ranks]}
        no_valid_candidate : bool
    """
    if not isinstance(candidates, list):
        candidates = []

    # Step 1: Validate each candidate independently. Never drop a candidate.
    enhanced: list[dict[str, Any]] = []
    for candidate in candidates:
        original = candidate if isinstance(candidate, dict) else {}
        validation = validate_candidate(
            original.get("smiles"),
            reactants,
        )
        enhanced.append(
            _enhance_candidate(
                candidate,
                validation,
                _field_reasons(candidate),
            )
        )

    # Step 2: Deduplicate valid candidates by canonical SMILES.
    # Keep the lowest model_rank for each canonical SMILES and retain every
    # duplicate with explicit metadata pointing at the group leader.
    valid_by_canonical: dict[str, list[dict[str, Any]]] = {}
    for cand in enhanced:
        if not cand.get("chemical_valid"):
            continue
        canonical = cand.get("canonical_smiles")
        if not canonical:
            continue
        valid_by_canonical.setdefault(canonical, []).append(cand)

    duplicate_groups: dict[str, list[int]] = {}
    for canonical, group in valid_by_canonical.items():
        ordered = sorted(group, key=lambda c: c["model_rank"])
        leader = ordered[0]
        duplicate_ranks: list[int] = []
        for duplicate in ordered[1:]:
            duplicate["is_duplicate"] = True
            duplicate["duplicate_of_rank"] = leader["model_rank"]
            duplicate_ranks.append(duplicate["model_rank"])
        if duplicate_ranks:
            leader["is_duplicate"] = False
            leader["duplicate_of_rank"] = None
            leader["validation_results"]["duplicate_of_ranks"] = (
                duplicate_ranks
            )
            leader["validation_results"][
                "is_duplicate_group_leader"
            ] = True
            duplicate_groups[canonical] = duplicate_ranks

    # Step 3: Classify candidates.
    valid_candidates: list[dict[str, Any]] = []
    invalid_candidates: list[dict[str, Any]] = []
    duplicate_candidates: list[dict[str, Any]] = []

    for cand in enhanced:
        if not cand.get("chemical_valid"):
            invalid_candidates.append(cand)
        elif cand.get("is_duplicate"):
            duplicate_candidates.append(cand)
        else:
            valid_candidates.append(cand)

    # Step 4: Select the lowest-rank valid non-duplicate candidate.
    selected_candidate: dict[str, Any] | None = None
    if valid_candidates:
        selected_candidate = min(
            valid_candidates, key=lambda c: c["model_rank"]
        )

    no_valid_candidate = selected_candidate is None

    return {
        "candidates": enhanced,
        "selected_candidate": selected_candidate,
        "valid_candidates": valid_candidates,
        "invalid_candidates": invalid_candidates,
        "duplicate_candidates": duplicate_candidates,
        "duplicate_groups": duplicate_groups,
        "no_valid_candidate": no_valid_candidate,
    }
