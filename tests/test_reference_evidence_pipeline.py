"""Tests for RAG reference extraction and evidence judging."""

from __future__ import annotations

from types import SimpleNamespace

from tools.verification.evidence_judge import (
    evidence_judge_accepts,
    judge_reference_evidence,
    validate_evidence_judge_result,
)
from tools.verification.reference_extraction import (
    extract_reference_evidence,
    validate_extracted_reference,
)
from tools.verification.reference_pipeline import resolve_reference_evidence
from tools.verification.product_correctness import classify_product_correctness
import agents.verifier as verifier_module


def _chunk(content: str, **extra) -> dict:
    return {
        "chunk_id": "chunk-1",
        "content": content,
        "source": "paper.pdf",
        "page": 4,
        "metadata": {"document_id": "doc-1", "pdf_name": "paper.pdf"},
        **extra,
    }


def _judge_payload(**overrides) -> dict:
    payload = {
        "reaction_relevance": "same_reaction",
        "product_explicitly_supported": True,
        "evidence_assessment": "sufficient",
        "contradictions": [],
        "evidence_confidence": "high",
        "reasoning": "The passage explicitly reports the product for this reaction.",
        "source_references": [{"source": "paper.pdf", "page": 4}],
    }
    payload.update(overrides)
    return payload


def test_reference_extraction_validates_and_preserves_provenance():
    result = extract_reference_evidence(
        [_chunk("Reported product SMILES: CCO")],
        reaction={"reactant_smiles": "CCBr"},
    )

    assert result["extraction_status"] == "validated"
    evidence = result["references"][0]
    assert evidence["original_product_smiles"] == "CCO"
    assert evidence["normalized_product_smiles"] == "CCO"
    assert evidence["source"] == "paper.pdf"
    assert evidence["document_id"] == "doc-1"
    assert evidence["page"] == 4
    assert validate_extracted_reference(evidence)
    assert evidence["trusted"] is False


def test_reference_extraction_rejects_invalid_missing_and_ambiguous_products():
    invalid = extract_reference_evidence([_chunk("Product SMILES: not-a-smiles")])
    missing_provenance = extract_reference_evidence([
        {"content": "Product SMILES: CCO"}
    ])
    ambiguous = extract_reference_evidence([
        _chunk("Product SMILES: CCO; Product SMILES: CC=O")
    ])

    assert invalid["references"] == []
    assert invalid["rejected"][0]["extraction_status"] == "invalid"
    assert missing_provenance["rejected"][0]["rejection_reason"] == "missing_provenance"
    assert ambiguous["rejected"][0]["extraction_status"] == "ambiguous"


def test_structured_product_field_is_preferred_over_generic_similarity_text():
    result = extract_reference_evidence([
        _chunk(
            "This is a related reaction and does not establish the requested product.",
            reference_product_smiles="CCO",
        )
    ])
    assert result["references"][0]["extraction_method"] == (
        "structured:reference_product_smiles"
    )


def test_evidence_judge_accepts_only_valid_structured_json():
    response = SimpleNamespace(content=__import__("json").dumps(_judge_payload()))
    result = judge_reference_evidence(
        reaction={"reactant_smiles": "CCBr"},
        predicted_product_smiles="CCO",
        extracted_reference={"product_smiles": "CCO"},
        supporting_passages=[_chunk("Reported product SMILES: CCO")],
        llm=lambda prompt: response,
    )

    assert result["evidence_assessment"] == "sufficient"
    assert evidence_judge_accepts(result)


def test_evidence_judge_rejects_irrelevant_malformed_and_unavailable_results():
    irrelevant = judge_reference_evidence(
        reaction={},
        predicted_product_smiles="CCO",
        extracted_reference={"product_smiles": "CCO"},
        supporting_passages=[_chunk("unrelated")],
        llm=lambda prompt: SimpleNamespace(
            content=__import__("json").dumps(
                _judge_payload(
                    reaction_relevance="irrelevant",
                    product_explicitly_supported=False,
                    evidence_assessment="unsupported",
                    evidence_confidence="low",
                )
            )
        ),
    )
    malformed = judge_reference_evidence(
        reaction={},
        predicted_product_smiles="CCO",
        extracted_reference={"product_smiles": "CCO"},
        supporting_passages=[],
        llm=lambda prompt: SimpleNamespace(content="not json"),
    )
    unavailable = judge_reference_evidence(
        reaction={},
        predicted_product_smiles="CCO",
        extracted_reference={"product_smiles": "CCO"},
        supporting_passages=[],
        llm=lambda prompt: (_ for _ in ()).throw(RuntimeError("offline")),
    )

    assert not evidence_judge_accepts(irrelevant)
    assert malformed["evidence_assessment"] == "unavailable"
    assert unavailable["evidence_confidence"] == "unknown"


def test_pipeline_promotes_only_sufficient_same_reaction_evidence():
    state = {
        "smiles": "CCBr",
        "canonical_smiles": "CCBr",
        "conditions": {},
        "mechanism": "SN2",
        "retrieved_context": [_chunk("Reported product SMILES: CCO")],
        "reference_evidence": [],
    }

    accepted = resolve_reference_evidence(
        state,
        predicted_product_smiles="CCO",
        judge=lambda **kwargs: _judge_payload(),
    )
    rejected = resolve_reference_evidence(
        state,
        predicted_product_smiles="CCO",
        judge=lambda **kwargs: _judge_payload(
            reaction_relevance="related",
            evidence_assessment="insufficient",
        ),
    )

    assert accepted["reference_evidence"][0]["trusted"] is True
    assert accepted["reference_evidence"][0]["reaction_specific"] is True
    assert rejected["reference_evidence"] == []
    assert rejected["reference_evidence_judgements"][0]["trusted"] is False


def test_judged_reference_drives_deterministic_classifier_not_llm_plausibility():
    state = {
        "reference_evidence": [{
            "product_smiles": "CCO",
            "source": "paper.pdf",
            "trusted": True,
            "reaction_specific": True,
            "product_explicit": True,
            "evidence_confidence": "high",
        }]
    }
    result = classify_product_correctness(
        state,
        predicted_smiles="CCBr",
        structural_validation_status="PASS",
    )
    assert result["correctness_label"] == "INCORRECT"
    assert result["reference_match"] == "MISMATCH"


def test_judge_schema_rejects_unsupported_conclusion():
    assert validate_evidence_judge_result({"correctness": "CORRECT"}) is None


def test_verifier_consumes_resolved_reference_evidence(monkeypatch):
    evidence = {
        "product_smiles": "CCO",
        "source": "paper.pdf",
        "trusted": True,
        "reaction_specific": True,
        "product_explicit": True,
        "evidence_confidence": "high",
    }
    monkeypatch.setattr(
        verifier_module,
        "resolve_reference_evidence",
        lambda state, *, predicted_product_smiles: {
            "reference_evidence": [evidence],
            "reference_evidence_extraction": {"references": []},
            "reference_evidence_judgements": [],
        },
    )

    result = verifier_module.verifier_agent({
        "prediction": "CCO",
        "prediction_metadata": {"model": "ReactionT5v2-test"},
        "warnings": [],
        "mechanism": "SN2",
        "retrieved_context": [],
    })

    assert result["correctness_result"]["correctness_label"] == "CORRECT"
    assert result["verification_metadata"]["reference_evidence"][0]["trusted"]
