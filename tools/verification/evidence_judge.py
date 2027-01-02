"""Separate LLM evidence assessment for product-reference candidates.

The judge assesses the quality and relevance of evidence only. It never
normalizes products or chooses the final correctness label; those remain
deterministic responsibilities of ``product_correctness.py``.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Callable

from utils.llm import call_llm


logger = logging.getLogger(__name__)
_REACTION_RELEVANCE = {"same_reaction", "related", "irrelevant", "unknown"}
_ASSESSMENTS = {"sufficient", "insufficient", "conflicting", "unsupported", "unavailable"}
_CONFIDENCES = {"high", "medium", "low", "unknown"}


def _default_result(reason: str, sources: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "reaction_relevance": "unknown",
        "product_explicitly_supported": False,
        "evidence_assessment": "unavailable",
        "contradictions": [],
        "evidence_confidence": "unknown",
        "reasoning": reason,
        "source_references": sources or [],
    }


def _json_payload(response: Any) -> Any:
    content = (
        response.get("content")
        if isinstance(response, dict)
        else getattr(response, "content", response)
    )
    if isinstance(content, dict):
        return content
    if isinstance(content, list):
        content = "".join(str(item) for item in content)
    if not isinstance(content, str):
        return None
    text = content.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.startswith("json"):
            text = text[4:].lstrip()
    try:
        return json.loads(text)
    except (TypeError, ValueError, json.JSONDecodeError):
        return None


def validate_evidence_judge_result(value: Any) -> dict[str, Any] | None:
    """Validate the judge schema and reject unsupported conclusions."""
    if not isinstance(value, dict):
        return None
    relevance = value.get("reaction_relevance")
    assessment = value.get("evidence_assessment")
    confidence = value.get("evidence_confidence")
    explicitly_supported = value.get("product_explicitly_supported")
    if relevance not in _REACTION_RELEVANCE or assessment not in _ASSESSMENTS:
        return None
    if confidence not in _CONFIDENCES or not isinstance(explicitly_supported, bool):
        return None
    contradictions = value.get("contradictions", [])
    if not isinstance(contradictions, list) or not all(isinstance(item, str) for item in contradictions):
        return None
    sources = value.get("source_references", [])
    if not isinstance(sources, list) or not all(isinstance(item, dict) for item in sources):
        return None
    reasoning = value.get("reasoning", "")
    if not isinstance(reasoning, str):
        return None
    return {
        "reaction_relevance": relevance,
        "product_explicitly_supported": explicitly_supported,
        "evidence_assessment": assessment,
        "contradictions": contradictions,
        "evidence_confidence": confidence,
        "reasoning": reasoning[:2000],
        "source_references": sources,
    }


def judge_reference_evidence(
    *,
    reaction: dict[str, Any],
    predicted_product_smiles: str,
    extracted_reference: dict[str, Any],
    supporting_passages: list[dict[str, Any]],
    llm: Callable[[str], Any] = call_llm,
) -> dict[str, Any]:
    """Assess one extracted reference candidate, failing closed on errors."""
    sources = [
        {
            key: value
            for key, value in (
                ("source", passage.get("source")),
                (
                    "document_id",
                    passage.get("document_id")
                    or (passage.get("metadata") or {}).get("document_id"),
                ),
                ("chunk_id", passage.get("chunk_id")),
                (
                    "page",
                    passage.get("page")
                    or (passage.get("metadata") or {}).get("page"),
                ),
            )
            if value is not None and value != ""
        }
        for passage in supporting_passages
        if isinstance(passage, dict)
    ]
    prompt = json.dumps(
        {
            "task": "Assess evidence quality only. Do not decide chemical correctness.",
            "reaction": reaction,
            "predicted_product_smiles": predicted_product_smiles,
            "extracted_reference": extracted_reference,
            "supporting_passages": supporting_passages,
            "required_json": {
                "reaction_relevance": "same_reaction|related|irrelevant|unknown",
                "product_explicitly_supported": True,
                "evidence_assessment": "sufficient|insufficient|conflicting|unsupported",
                "contradictions": [],
                "evidence_confidence": "high|medium|low|unknown",
                "reasoning": "short explanation",
                "source_references": sources,
            },
        },
        ensure_ascii=False,
    )
    try:
        result = validate_evidence_judge_result(_json_payload(llm(prompt)))
    except Exception as error:
        logger.warning(
            "reference_evidence_judge_unavailable error_type=%s",
            type(error).__name__,
        )
        return _default_result(f"Evidence judge unavailable: {type(error).__name__}", sources)
    if result is None:
        logger.warning("reference_evidence_judge_invalid_response")
        return _default_result(
            "Evidence judge returned an invalid structured response.",
            sources,
        )
    return result


def evidence_judge_accepts(result: dict[str, Any]) -> bool:
    """Return whether judge output may promote extraction to trusted evidence."""
    return bool(
        result.get("reaction_relevance") == "same_reaction"
        and result.get("product_explicitly_supported") is True
        and result.get("evidence_assessment") == "sufficient"
        and result.get("evidence_confidence") in {"high", "medium"}
        and not result.get("contradictions")
    )

