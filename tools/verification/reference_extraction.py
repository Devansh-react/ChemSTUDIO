"""Deterministic extraction and validation of product evidence from RAG chunks.

Extraction is deliberately conservative.  It accepts structured product
fields or an explicitly labelled ``Product SMILES: ...`` passage, validates
the value with RDKit, and preserves provenance.  It never marks literature
evidence as trusted; that decision belongs to the separate evidence judge.
"""

from __future__ import annotations

import re
from typing import Any

from rdkit import Chem

from tools.verification.product_correctness import _canonical_components


_PRODUCT_MARKER = re.compile(
    r"(?im)\b(?:reference\s+product|reported\s+product|product)\s*"
    r"(?:smiles)?\s*[:=]\s*([^\s,;|]+)"
)


def _provenance(chunk: dict[str, Any]) -> dict[str, Any]:
    metadata = chunk.get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    source = chunk.get("source") or metadata.get("pdf_name") or metadata.get("source")
    document_id = (
        chunk.get("document_id")
        or metadata.get("document_id")
        or metadata.get("document_checksum")
    )
    page = chunk.get("page")
    if page is None:
        page = metadata.get("page")
    result = {
        key: value
        for key, value in (
            ("source", source),
            ("document_id", document_id),
            ("chunk_id", chunk.get("chunk_id")),
            ("page", page),
        )
        if value is not None and value != ""
    }
    content = chunk.get("content") or chunk.get("text")
    if isinstance(content, str) and content.strip():
        result["excerpt"] = content.strip()[:500]
    return result


def _candidate_smiles(chunk: dict[str, Any]) -> tuple[list[str], str]:
    """Return explicit product candidates and how they were obtained."""
    metadata = chunk.get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    for key in (
        "reference_product_smiles",
        "reported_product_smiles",
        "product_smiles",
    ):
        value = chunk.get(key)
        if value is None:
            value = metadata.get(key)
        if isinstance(value, str) and value.strip():
            return [value.strip()], f"structured:{key}"
        if isinstance(value, list):
            values = [item.strip() for item in value if isinstance(item, str) and item.strip()]
            if values:
                return values, f"structured:{key}"

    content = chunk.get("content") or chunk.get("text")
    if not isinstance(content, str) or not content.strip():
        return [], "missing"
    matches = [match.strip() for match in _PRODUCT_MARKER.findall(content) if match.strip()]
    return matches, "labelled_passage" if matches else "missing"


def extract_reference_evidence(
    retrieved_context: list[dict[str, Any]] | None,
    *,
    reaction: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Extract explicit, RDKit-validated product evidence from RAG chunks.

    The returned references are *candidate* evidence.  ``trusted`` is always
    false here, even for a valid SMILES, until the evidence judge confirms
    reaction relevance and explicit support.
    """
    reaction = reaction if isinstance(reaction, dict) else {}
    references: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    chunks = retrieved_context if isinstance(retrieved_context, list) else []

    for chunk in chunks:
        if not isinstance(chunk, dict):
            continue
        provenance = _provenance(chunk)
        candidates, extraction_method = _candidate_smiles(chunk)
        if not candidates:
            continue
        if not any(
            provenance.get(key)
            for key in ("source", "document_id", "chunk_id", "page")
        ):
            rejected.append({
                "extraction_status": "rejected",
                "rejection_reason": "missing_provenance",
                "original_product_smiles": candidates,
            })
            continue
        if len(candidates) != 1:
            rejected.append({
                **provenance,
                "extraction_status": "ambiguous",
                "rejection_reason": "multiple_product_candidates",
                "original_product_smiles": candidates,
            })
            continue

        original = candidates[0]
        normalized = _canonical_components(original)
        if normalized is None:
            rejected.append({
                **provenance,
                "extraction_status": "invalid",
                "rejection_reason": "rdkit_validation_failed",
                "original_product_smiles": original,
            })
            continue

        metadata = chunk.get("metadata")
        metadata = metadata if isinstance(metadata, dict) else {}
        references.append({
            **provenance,
            "original_product_smiles": original,
            "product_smiles": original,
            "normalized_product_smiles": ".".join(normalized),
            "reactant_smiles": (
                chunk.get("reactant_smiles")
                or metadata.get("reactant_smiles")
                or reaction.get("reactant_smiles")
            ),
            "reaction_conditions": (
                chunk.get("reaction_conditions")
                or metadata.get("reaction_conditions")
                or reaction.get("conditions")
            ),
            "reaction_id": chunk.get("reaction_id") or metadata.get("reaction_id"),
            "extraction_method": extraction_method,
            "extraction_confidence": "high" if extraction_method.startswith("structured:") else "medium",
            "extraction_status": "validated",
            "smiles_valid": True,
            "trusted": False,
            "reaction_specific": False,
            "product_explicit": True,
        })

    return {
        "references": references,
        "rejected": rejected,
        "extraction_status": (
            "validated" if references else "no_valid_reference"
        ),
    }


def validate_extracted_reference(evidence: dict[str, Any]) -> bool:
    """Validate an extracted evidence record before it reaches the judge."""
    if not isinstance(evidence, dict):
        return False
    original = evidence.get("original_product_smiles") or evidence.get("product_smiles")
    normalized = _canonical_components(original)
    return bool(
        normalized is not None
        and evidence.get("extraction_status") == "validated"
        and evidence.get("smiles_valid") is True
        and bool(evidence.get("source") or evidence.get("document_id") or evidence.get("chunk_id"))
    )

