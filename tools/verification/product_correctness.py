"""Evidence-based product correctness classification.

This module deliberately does not infer chemistry from an LLM, a mechanism,
or a rank score.  A prediction can be labelled ``CORRECT`` or ``INCORRECT``
only when a trusted, reaction-specific reference product is supplied by an
upstream curated/golden-data resolver or an explicitly marked evidence
extractor.  Ordinary retrieved literature chunks therefore remain useful
provenance, but cannot silently become a reference.
"""

from __future__ import annotations

from collections import Counter
from typing import Any

from rdkit import Chem


LABELS = ("CORRECT", "INCORRECT", "UNCERTAIN")


def _canonical_components(smiles: object) -> tuple[str, ...] | None:
    """Return canonical isomeric components without dropping salts/fragments."""
    if not isinstance(smiles, str) or not smiles.strip():
        return None
    try:
        molecule = Chem.MolFromSmiles(smiles)
    except Exception:
        return None
    if molecule is None:
        return None

    components: list[str] = []
    for fragment in Chem.MolToSmiles(molecule, canonical=True, isomericSmiles=True).split("."):
        fragment_molecule = Chem.MolFromSmiles(fragment)
        if fragment_molecule is None:
            return None
        components.append(
            Chem.MolToSmiles(
                fragment_molecule,
                canonical=True,
                isomericSmiles=True,
            )
        )
    return tuple(sorted(components))


def compare_reference_products(
    predicted_smiles: object,
    reference_smiles: object,
) -> dict[str, Any]:
    """Compare products under a conservative RDKit equivalence policy.

    Atom ordering and disconnected-component ordering are normalized.  Salts,
    charges, and stereochemistry are retained; a difference in those features
    is not silently erased.  ``UNKNOWN`` is reserved for structures that RDKit
    cannot compare confidently.
    """
    predicted = _canonical_components(predicted_smiles)
    reference = _canonical_components(reference_smiles)
    if predicted is None or reference is None:
        return {
            "reference_match": "UNKNOWN",
            "predicted_normalized": None,
            "reference_normalized": None,
            "comparison_reason": "RDKit could not normalize both products.",
        }

    predicted_normalized = ".".join(predicted)
    reference_normalized = ".".join(reference)
    matches = predicted == reference
    return {
        "reference_match": "MATCH" if matches else "MISMATCH",
        "predicted_normalized": predicted_normalized,
        "reference_normalized": reference_normalized,
        "comparison_reason": (
            "Products are equivalent after canonical isomeric normalization."
            if matches
            else "Canonical isomeric components differ."
        ),
    }


def _provenance(evidence: dict[str, Any]) -> dict[str, Any]:
    """Keep only serializable, traceable source details in the result."""
    metadata = evidence.get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    source = (
        evidence.get("source")
        or evidence.get("source_name")
        or evidence.get("document_id")
        or metadata.get("pdf_name")
        or metadata.get("source")
    )
    document_id = evidence.get("document_id") or metadata.get("document_id")
    chunk_id = evidence.get("chunk_id")
    page = evidence.get("page")
    if page is None:
        page = metadata.get("page")

    result: dict[str, Any] = {}
    for key, value in (
        ("source", source),
        ("document_id", document_id),
        ("chunk_id", chunk_id),
        ("page", page),
    ):
        if value is not None and value != "":
            result[key] = value
    content = evidence.get("content") or evidence.get("text")
    if isinstance(content, str) and content.strip():
        result["excerpt"] = content.strip()[:500]
    return result


def _candidate_evidence(state: dict[str, Any]) -> list[dict[str, Any]]:
    """Collect explicit reference candidates without guessing from prose."""
    candidates: list[dict[str, Any]] = []

    direct = state.get("reference_evidence")
    if isinstance(direct, dict):
        direct = [direct]
    if isinstance(direct, list):
        candidates.extend(item for item in direct if isinstance(item, dict))

    reference_product = state.get("reference_product")
    if isinstance(reference_product, dict):
        candidates.append(reference_product)
    elif isinstance(reference_product, str):
        candidates.append({
            "product_smiles": reference_product,
            "source": state.get("reference_source"),
            "trusted": state.get("reference_trusted") is True,
            "reaction_specific": state.get("reference_reaction_specific") is True,
            "product_explicit": True,
        })

    for chunk in state.get("retrieved_context") or []:
        if not isinstance(chunk, dict):
            continue
        metadata = chunk.get("metadata")
        metadata = metadata if isinstance(metadata, dict) else {}
        product = (
            chunk.get("reference_product_smiles")
            or chunk.get("product_smiles")
            or metadata.get("reference_product_smiles")
            or metadata.get("product_smiles")
        )
        if product is None:
            continue
        candidates.append({
            "product_smiles": product,
            "source": chunk.get("source") or metadata.get("pdf_name"),
            "document_id": metadata.get("document_id"),
            "chunk_id": chunk.get("chunk_id"),
            "page": chunk.get("page") or metadata.get("page"),
            "content": chunk.get("content"),
            "trusted": chunk.get("trusted_reference") is True
            or metadata.get("trusted_reference") is True,
            "reaction_specific": chunk.get("reaction_specific") is True
            or metadata.get("reaction_specific") is True,
            "product_explicit": chunk.get("product_explicit") is True
            or metadata.get("product_explicit") is True,
        })
    return candidates


def _trusted_references(
    candidates: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    trusted: list[dict[str, Any]] = []
    sources: list[dict[str, Any]] = []
    for evidence in candidates:
        source = _provenance(evidence)
        if source:
            sources.append(source)
        product = (
            evidence.get("product_smiles")
            or evidence.get("reference_product_smiles")
            or evidence.get("reference_product")
        )
        if (
            isinstance(product, str)
            and evidence.get("trusted") is True
            and evidence.get("reaction_specific") is True
            and evidence.get("product_explicit") is True
            and source
        ):
            normalized = _canonical_components(product)
            if normalized is not None:
                trusted.append({
                    "product_smiles": product,
                    "normalized": ".".join(normalized),
                    "source": source,
                    "evidence_confidence": evidence.get("evidence_confidence"),
                })
    return trusted, sources


def classify_product_correctness(
    state: dict[str, Any],
    *,
    predicted_smiles: object,
    structural_validation_status: str,
    structural_validation_reason: str | None = None,
) -> dict[str, Any]:
    """Return the authoritative, serializable correctness result."""
    status = structural_validation_status
    if status not in {"PASS", "FAIL", "UNKNOWN"}:
        status = "UNKNOWN"

    candidates = _candidate_evidence(state)
    trusted, sources = _trusted_references(candidates)
    base: dict[str, Any] = {
        "correctness_label": "UNCERTAIN",
        "correctness_reason": "No definitive correctness decision was made.",
        "structural_validation_status": status,
        "reference_available": bool(trusted),
        "reference_match": "UNKNOWN",
        "reference_product": None,
        "evidence_sources": sources,
        "evidence_confidence": "insufficient",
        "uncertainty_reason": None,
    }

    if status == "FAIL":
        base.update({
            "correctness_label": "INCORRECT",
            "correctness_reason": (
                structural_validation_reason
                or "The predicted product failed structural validation."
            ),
            "evidence_confidence": "not_applicable",
        })
        return base
    if status == "UNKNOWN":
        base.update({
            "correctness_reason": "Structural validation was unavailable or inconclusive.",
            "uncertainty_reason": "structural_validation_unavailable",
        })
        return base
    if not trusted:
        base.update({
            "correctness_reason": (
                "The product is structurally valid, but no trusted, "
                "reaction-specific reference product is available."
            ),
            "uncertainty_reason": "no_trusted_reference",
        })
        return base

    normalized_references = Counter(item["normalized"] for item in trusted)
    if len(normalized_references) != 1:
        base.update({
            "reference_available": True,
            "evidence_confidence": "conflicting",
            "correctness_reason": (
                "Trusted reaction-specific sources provide conflicting "
                "reference products."
            ),
            "uncertainty_reason": "conflicting_trusted_references",
        })
        return base

    reference = trusted[0]
    evidence_confidences = {
        item.get("evidence_confidence")
        for item in trusted
        if item.get("evidence_confidence")
    }
    if "medium" in evidence_confidences:
        aggregate_evidence_confidence = "medium"
    elif "high" in evidence_confidences:
        aggregate_evidence_confidence = "high"
    else:
        aggregate_evidence_confidence = "trusted"
    comparison = compare_reference_products(
        predicted_smiles,
        reference["product_smiles"],
    )
    base.update({
        "reference_product": comparison.get("reference_normalized"),
        "reference_match": comparison["reference_match"],
        "evidence_confidence": aggregate_evidence_confidence,
    })
    if comparison["reference_match"] == "MATCH":
        base.update({
            "correctness_label": "CORRECT",
            "correctness_reason": (
                "The structurally valid product matches the trusted, "
                "reaction-specific reference under canonical isomeric "
                "normalization."
            ),
        })
    elif comparison["reference_match"] == "MISMATCH":
        base.update({
            "correctness_label": "INCORRECT",
            "correctness_reason": (
                "The structurally valid product does not match the trusted, "
                "reaction-specific reference product."
            ),
        })
    else:
        base.update({
            "correctness_reason": "The reference comparison was inconclusive.",
            "uncertainty_reason": "reference_comparison_inconclusive",
        })
    return base

