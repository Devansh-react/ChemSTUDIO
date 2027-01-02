"""Orchestration for extracted RAG evidence and its evidence-quality judge."""

from __future__ import annotations

from typing import Any, Callable

from tools.verification.evidence_judge import evidence_judge_accepts, judge_reference_evidence
from tools.verification.reference_extraction import extract_reference_evidence, validate_extracted_reference


def resolve_reference_evidence(
    state: dict[str, Any],
    *,
    predicted_product_smiles: str,
    judge: Callable[..., dict[str, Any]] = judge_reference_evidence,
) -> dict[str, Any]:
    """Merge curated evidence with conservatively judged RAG evidence."""
    existing = state.get("reference_evidence")
    existing = existing if isinstance(existing, list) else []
    resolved = [item for item in existing if isinstance(item, dict)]

    extraction = extract_reference_evidence(
        state.get("retrieved_context") or [],
        reaction={
            "reactant_smiles": state.get("canonical_smiles") or state.get("smiles"),
            "conditions": state.get("conditions") or {},
            "mechanism": state.get("mechanism"),
        },
    )
    judged: list[dict[str, Any]] = []
    passages = state.get("retrieved_context") or []
    for candidate in extraction["references"]:
        if not validate_extracted_reference(candidate):
            continue
        assessment = judge(
            reaction={
                "reactant_smiles": state.get("canonical_smiles") or state.get("smiles"),
                "conditions": state.get("conditions") or {},
            },
            predicted_product_smiles=predicted_product_smiles,
            extracted_reference=candidate,
            supporting_passages=passages,
        )
        judged_candidate = {
            **candidate,
            "llm_evidence_judge": assessment,
            "evidence_confidence": assessment.get("evidence_confidence"),
        }
        if evidence_judge_accepts(assessment):
            judged_candidate.update({
                "trusted": True,
                "reaction_specific": True,
                "product_explicit": True,
            })
            resolved.append(judged_candidate)
        judged.append(judged_candidate)

    return {
        "reference_evidence": resolved,
        "reference_evidence_extraction": extraction,
        "reference_evidence_judgements": judged,
    }

