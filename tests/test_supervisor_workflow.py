"""Regression tests for SupervisorAgent workflow traversal and error handling.

These tests exercise the real LangGraph routing, the real ProductRanker agent
wrapper, and the real retry middleware using lightweight fakes for agents that
would otherwise call the remote model or LLM providers.
"""

from __future__ import annotations

from typing import Any

import pytest

import agents.supervisor as supervisor_module
from agents.product_ranker_agent import product_ranker_agent
from agents.supervisor import SupervisorAgent
from graph.state import create_prediction_state
from middleware.post_review import require_post_prediction_review
from middleware.retry import should_retry_prediction


FULL_PLAN = [
    "validator",
    "retriever",
    "pre_review",
    "predictor",
    "product_ranker",
    "verifier",
    "mechanism_inference",
    "confidence_assessment",
    "explainer",
]


def _candidate(rank: int = 1, smiles: str = "CC=O") -> dict[str, Any]:
    return {
        "model_rank": rank,
        "smiles": smiles,
        "model_score": -0.1,
        "canonical_smiles": smiles,
        "chemical_valid": True,
        "rejected": False,
        "rejection_reason": None,
        "validation_results": {
            "is_valid": True,
            "smiles_is_valid": True,
            "rdkit_parse_valid": True,
            "canonicalization_valid": True,
            "canonical_smiles": smiles,
            "is_reactant_duplicate": False,
            "is_empty": False,
            "is_malformed": False,
            "reasons": [],
        },
        "is_duplicate": False,
        "duplicate_of_rank": None,
    }


def _prediction_metadata(smiles: str = "CC=O") -> dict[str, Any]:
    candidates = [_candidate(1, smiles)]
    return {
        "model": "ReactionT5v2-test",
        "version": "test",
        "model_reactants": "CCO",
        "candidates": candidates,
        "candidate_validation": {
            "no_valid_candidate": False,
            "total_candidates": 1,
            "valid_candidate_count": 1,
            "invalid_candidate_count": 0,
            "duplicate_candidate_count": 0,
            "selected_model_rank": 1,
            "selected_model_score": -0.1,
            "selected_smiles": smiles,
            "selected_canonical_smiles": smiles,
        },
        "selected_model_rank": 1,
        "selected_model_score": -0.1,
        "selected_smiles": smiles,
        "selected_canonical_smiles": smiles,
    }


def _registry(
    calls: list[str],
    *,
    verifier=None,
    ranker_status: str = "ranked",
) -> dict[str, Any]:
    def node(name: str, status: str, **extra: Any):
        def call(state):
            calls.append(name)
            return {"status": status, "current_agent": name, **extra}

        return call

    def predictor(state):
        calls.append("predictor")
        return {
            "status": "predicted",
            "current_agent": "predictor",
            "prediction": "CC=O",
            "confidence": 0.9,
            "mechanism": "Oxidation",
            "prediction_metadata": _prediction_metadata(),
        }

    def ranker(state):
        calls.append("product_ranker")
        result = product_ranker_agent(state)
        if ranker_status != "ranked":
            result["status"] = ranker_status
        return result

    registry: dict[str, Any] = {
        "validator": {
            "callable": node(
                "validator", "validated", canonical_smiles="CCO"
            ),
            "middleware": [],
        },
        "retriever": {
            "callable": node(
                "retriever",
                "retrieved",
                retrieved_context=[],
                external_doc_available=False,
            ),
            "middleware": [],
        },
        "pre_review": {
            "callable": node("pre_review", "pre_reviewed"),
            "middleware": [],
        },
        "predictor": {"callable": predictor, "middleware": []},
        "product_ranker": {"callable": ranker, "middleware": []},
        "verifier": {
            "callable": verifier
            or node(
                "verifier",
                "verified",
                validation_results={
                    "product_validation": True,
                    "retrieved_context_validation": True,
                    "mechanism_validation": True,
                },
                validation_scores={
                    "context_score": 0.8,
                    "mechanism_score": 0.8,
                },
            ),
            "middleware": [
                {
                    "name": "retry",
                    "position": "after",
                    "callable": should_retry_prediction,
                },
                {
                    "name": "post_review",
                    "position": "after",
                    "callable": require_post_prediction_review,
                },
            ],
        },
        "mechanism_inference": {
            "callable": node(
                "mechanism_inference",
                "mechanism_inferred",
                mechanism_inference={
                    "mechanism": "SN2",
                    "confidence_level": "high",
                    "evidence": [],
                    "reasoning": "test inference",
                    "candidate_scores": {},
                    "factors": {},
                    "version": "1.0.0",
                },
            ),
            "middleware": [],
        },
        "confidence_assessment": {
            "callable": node(
                "confidence_assessment",
                "confidence_assessed",
                confidence_assessment={
                    "confidence_level": "high",
                    "raw_index": 85.0,
                    "signal_scores": {},
                    "weights": {},
                    "uncertainty_indicators": [],
                    "version": "1.0.0",
                },
                confidence_level="high",
            ),
            "middleware": [],
        },
        "explainer": {
            "callable": node(
                "explainer",
                "explained",
                explanation_report="Structured explanation",
            ),
            "middleware": [],
        },
    }
    return registry


def _state():
    state = create_prediction_state("CCO", {"solvent": "DMF"}, "Oxidation")
    state["skip_human_review"] = True
    return state


def test_workflow_completes_after_product_ranker(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(
        supervisor_module, "AGENT_REGISTRY", _registry(calls)
    )

    result = SupervisorAgent().run(_state())

    assert result["status"] == "completed"
    assert result["workflow_plan"] == FULL_PLAN
    assert result["workflow_index"] == len(FULL_PLAN)
    assert result["next_agent"] == "__end__"
    assert calls == FULL_PLAN
    assert result["prediction"] == "CC=O"
    assert result["product_ranking"]["total_eligible"] == 1
    assert result["validation_results"]["product_validation"] is True


def test_verifier_retry_plan_includes_product_ranker(monkeypatch):
    calls: list[str] = []
    attempts = {"count": 0}

    def verifier(state):
        calls.append("verifier")
        attempts["count"] += 1
        if attempts["count"] == 1:
            return {
                "status": "verified",
                "current_agent": "verifier",
                "validation_results": {
                    "product_validation": False,
                    "retrieved_context_validation": True,
                    "mechanism_validation": True,
                },
                "validation_scores": {
                    "context_score": 0.8,
                    "mechanism_score": 0.8,
                },
            }
        return {
            "status": "verified",
            "current_agent": "verifier",
            "validation_results": {
                "product_validation": True,
                "retrieved_context_validation": True,
                "mechanism_validation": True,
            },
            "validation_scores": {
                "context_score": 0.8,
                "mechanism_score": 0.8,
            },
        }

    monkeypatch.setattr(
        supervisor_module,
        "AGENT_REGISTRY",
        _registry(calls, verifier=verifier),
    )

    result = SupervisorAgent().run(_state())

    assert result["status"] == "completed"
    assert calls == [
        "validator",
        "retriever",
        "pre_review",
        "predictor",
        "product_ranker",
        "verifier",
        "predictor",
        "product_ranker",
        "verifier",
        "mechanism_inference",
        "confidence_assessment",
        "explainer",
    ]
    assert result["retry_count"]["predictor"] == 1
    assert result["product_ranking"]["total_eligible"] == 1


@pytest.mark.parametrize(
    ("target", "expected_plan"),
    [
        (
            "predictor",
            [
                "predictor",
                "product_ranker",
                "verifier",
                "mechanism_inference",
                "confidence_assessment",
                "explainer",
            ],
        ),
        (
            "retriever",
            [
                "retriever",
                "pre_review",
                "predictor",
                "product_ranker",
                "verifier",
                "mechanism_inference",
                "confidence_assessment",
                "explainer",
            ],
        ),
    ],
)
def test_retry_middleware_plans_keep_product_ranker_before_verifier(
    target, expected_plan
):
    supervisor = SupervisorAgent()
    state = _state()
    state["status"] = "verified"

    updated = supervisor.handle_middleware(
        state,
        "retry",
        {"retry": True, "target": target, "reason": "Validation failed."},
    )

    assert updated["workflow_plan"] == expected_plan
    assert updated["status"] == "retrying"
    assert updated["next_agent"] == expected_plan[0]
    assert updated["workflow_index"] == 0
    assert updated["workflow_plan"].index("product_ranker") > updated[
        "workflow_plan"
    ].index("predictor")
    assert updated["workflow_plan"].index("product_ranker") < updated[
        "workflow_plan"
    ].index("verifier")


def test_workflow_exception_preserves_partial_state_and_stage(monkeypatch):
    calls: list[str] = []

    def failing_verifier(state):
        calls.append("verifier")
        raise RuntimeError("verifier exploded")

    monkeypatch.setattr(
        supervisor_module,
        "AGENT_REGISTRY",
        _registry(calls, verifier=failing_verifier),
    )
    state = _state()
    state["warnings"] = ["input warning"]

    result = SupervisorAgent().run(state)

    assert result["status"] == "failed"
    assert result["current_agent"] == "verifier"
    assert result["prediction"] == "CC=O"
    assert result["product_ranking"]["total_eligible"] == 1
    assert result["workflow_index"] == 5
    assert result["workflow_error"]["stage"] == "verifier"
    assert result["workflow_error"]["error_type"] == "RuntimeError"
    assert result["workflow_error"]["message"] == "verifier exploded"
    assert result["workflow_error"]["last_completed_agent"] == "product_ranker"
    assert "input warning" in result["warnings"]
    assert any(
        "Workflow failed at verifier: RuntimeError: verifier exploded"
        in warning
        for warning in result["warnings"]
    )
    assert calls == [
        "validator",
        "retriever",
        "pre_review",
        "predictor",
        "product_ranker",
        "verifier",
    ]


def test_recursion_error_preserves_partial_state_and_stage(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(
        supervisor_module,
        "AGENT_REGISTRY",
        _registry(calls, ranker_status="unknown_status"),
    )
    state = _state()

    result = SupervisorAgent().run(state)

    assert result["status"] == "failed"
    assert result["prediction"] == "CC=O"
    assert result["product_ranking"]["total_eligible"] == 1
    assert result["workflow_error"]["stage"] == "supervisor"
    assert result["workflow_error"]["error_type"] == "GraphRecursionError"
    assert "Recursion limit" in result["workflow_error"]["message"]
    assert any(
        "Workflow failed at supervisor: GraphRecursionError"
        in warning
        for warning in result["warnings"]
    )
    assert calls[-1] == "product_ranker"


def test_reaction_state_schema_matches_agent_statuses_and_registry():
    from typing import get_args

    from utils.agent_registry import AGENT_REGISTRY
    from utils.schema import ReactionState

    status_values = set(get_args(ReactionState.__annotations__["status"]))
    assert {
        "initialized",
        "validated",
        "retrieved",
        "pre_reviewed",
        "predicted",
        "ranked",
        "verified",
        "explained",
        "retrying",
        "completed",
        "failed",
    } <= status_values

    current_agent_values = {
        value
        for arg in get_args(ReactionState.__annotations__["current_agent"])
        if arg is not type(None)
        for value in get_args(arg)
    }
    assert set(AGENT_REGISTRY) <= current_agent_values
    assert {
        "product_ranking",
        "product_ranking_version",
        "product_ranking_method",
        "workflow_error",
    } <= set(ReactionState.__annotations__)


def test_supervisor_advances_from_ranked_to_verifier():
    supervisor = SupervisorAgent()
    state = _state()
    state.update(
        {
            "workflow_plan": FULL_PLAN,
            "workflow_index": 4,
            "next_agent": "product_ranker",
            "status": "ranked",
        }
    )

    result = supervisor._supervisor_router(state)

    assert result.goto == "verifier"
    assert result.update["next_agent"] == "verifier"
    assert result.update["workflow_index"] == 5


def test_retriever_retry_workflow_passes_through_product_ranker(monkeypatch):
    calls: list[str] = []
    attempts = {"count": 0}

    def verifier(state):
        calls.append("verifier")
        attempts["count"] += 1
        context_ok = attempts["count"] > 1
        return {
            "status": "verified",
            "current_agent": "verifier",
            "validation_results": {
                "product_validation": True,
                "retrieved_context_validation": context_ok,
                "mechanism_validation": True,
            },
            "validation_scores": {
                "context_score": 0.8 if context_ok else 0.1,
                "mechanism_score": 0.8,
            },
        }

    monkeypatch.setattr(
        supervisor_module,
        "AGENT_REGISTRY",
        _registry(calls, verifier=verifier),
    )

    result = SupervisorAgent().run(_state())

    assert result["status"] == "completed"
    assert calls == [
        "validator",
        "retriever",
        "pre_review",
        "predictor",
        "product_ranker",
        "verifier",
        "retriever",
        "pre_review",
        "predictor",
        "product_ranker",
        "verifier",
        "mechanism_inference",
        "confidence_assessment",
        "explainer",
    ]
    assert result["retry_count"]["retriever"] == 1
    assert result["retry_count"]["workflow"] == 1
    assert result["product_ranking"]["total_eligible"] == 1


def test_verifier_retry_reranks_updated_prediction(monkeypatch):
    calls: list[str] = []
    verifier_attempts = {"count": 0}
    predictor_attempts = {"count": 0}

    def predictor(state):
        calls.append("predictor")
        predictor_attempts["count"] += 1
        smiles = "CC=O" if predictor_attempts["count"] == 1 else "CCC=O"
        return {
            "status": "predicted",
            "current_agent": "predictor",
            "prediction": smiles,
            "confidence": 0.9,
            "mechanism": "Oxidation",
            "prediction_metadata": _prediction_metadata(smiles),
        }

    def verifier(state):
        calls.append("verifier")
        verifier_attempts["count"] += 1
        passed = verifier_attempts["count"] > 1
        return {
            "status": "verified",
            "current_agent": "verifier",
            "validation_results": {
                "product_validation": passed,
                "retrieved_context_validation": True,
                "mechanism_validation": True,
            },
            "validation_scores": {
                "context_score": 0.8,
                "mechanism_score": 0.8,
            },
        }

    registry = _registry(calls, verifier=verifier)
    registry["predictor"] = {"callable": predictor, "middleware": []}
    monkeypatch.setattr(supervisor_module, "AGENT_REGISTRY", registry)

    result = SupervisorAgent().run(_state())

    assert result["status"] == "completed"
    assert calls == [
        "validator",
        "retriever",
        "pre_review",
        "predictor",
        "product_ranker",
        "verifier",
        "predictor",
        "product_ranker",
        "verifier",
        "mechanism_inference",
        "confidence_assessment",
        "explainer",
    ]
    assert result["retry_count"]["predictor"] == 1
    assert result["prediction"] == "CCC=O"
    ranking = result["product_ranking"]
    assert ranking["total_eligible"] == 1
    assert ranking["candidates"][0]["smiles"] == "CCC=O"
    assert ranking["candidates"][0]["rank_position"] == 1
    assert result["product_ranking_version"] == "1.0.0"
    assert result["product_ranking_method"] == "deterministic_factor_scoring_v1"


def test_agent_reported_failure_returns_failed_status(monkeypatch):
    calls: list[str] = []

    def failing_predictor(state):
        calls.append("predictor")
        return {
            "status": "failed",
            "current_agent": "predictor",
            "prediction": None,
            "warnings": list(state.get("warnings", []))
            + ["Prediction service unavailable."],
        }

    registry = _registry(calls)
    registry["predictor"] = {
        "callable": failing_predictor,
        "middleware": [],
    }
    monkeypatch.setattr(supervisor_module, "AGENT_REGISTRY", registry)

    result = SupervisorAgent().run(_state())

    assert result["status"] == "failed"
    assert result["current_agent"] == "predictor"
    assert result["prediction"] is None
    assert result.get("product_ranking") is None
    assert calls == ["validator", "retriever", "pre_review", "predictor"]
    assert any(
        "Prediction service unavailable." in warning
        for warning in result["warnings"]
    )


def test_workflow_exception_in_explainer_preserves_verified_state(monkeypatch):
    calls: list[str] = []

    def failing_explainer(state):
        calls.append("explainer")
        raise ValueError("explanation failed")

    registry = _registry(calls)
    registry["explainer"] = {
        "callable": failing_explainer,
        "middleware": [],
    }
    monkeypatch.setattr(supervisor_module, "AGENT_REGISTRY", registry)

    result = SupervisorAgent().run(_state())

    assert result["status"] == "failed"
    assert result["current_agent"] == "explainer"
    assert result["prediction"] == "CC=O"
    assert result["product_ranking"]["total_eligible"] == 1
    assert result["validation_results"]["product_validation"] is True
    assert result["validation_scores"]["context_score"] == 0.8
    assert result["workflow_error"]["stage"] == "explainer"
    assert result["workflow_error"]["error_type"] == "ValueError"
    assert result["workflow_error"]["message"] == "explanation failed"
    assert result["workflow_error"]["last_completed_agent"] == "confidence_assessment"
    assert any(
        "Workflow failed at explainer: ValueError: explanation failed"
        in warning
        for warning in result["warnings"]
    )
    assert calls == [
        "validator",
        "retriever",
        "pre_review",
        "predictor",
        "product_ranker",
        "verifier",
        "mechanism_inference",
        "confidence_assessment",
        "explainer",
    ]


def test_actual_registry_workflow_completes_all_stages(monkeypatch):
    from types import SimpleNamespace

    from utils.agent_registry import AGENT_REGISTRY

    assert set(FULL_PLAN) <= set(AGENT_REGISTRY)

    class FakePredictor:
        def __init__(self, request):
            self.request = request

        def predict(self):
            return {
                "prediction": "CC=O",
                "confidence": 0.9,
                "mechanism": "Oxidation",
                "prediction_metadata": _prediction_metadata(),
            }

        def close(self):
            pass

    retrieval_candidate = {
        "chunk_id": "stub-chunk",
        "content": "CC=O oxidation product reported in DMF.",
        "metadata": {
            "pdf_name": "stub.pdf",
            "page": 1,
            "section_heading": "Results",
        },
        "rank": 1,
        "rrf_score": 0.5,
    }

    def fake_rerank(query, candidates, top_k):
        return candidates[:top_k]

    monkeypatch.setattr("agents.predictor.ReactionPredictor", FakePredictor)
    monkeypatch.setattr(
        "agents.retriever.hybrid_retrieve_context",
        lambda **kwargs: [retrieval_candidate],
    )
    monkeypatch.setattr("agents.retriever.rerank_candidates", fake_rerank)
    monkeypatch.setattr(
        "tools.verification.Context_verifier.call_llm",
        lambda prompt: SimpleNamespace(content="0.9"),
    )
    monkeypatch.setattr(
        "tools.verification.mechaism_verifier.call_llm",
        lambda prompt: SimpleNamespace(content="0.9"),
    )
    monkeypatch.setattr(
        "agents.explainer.call_llm",
        lambda prompt: SimpleNamespace(content="Final explanation report"),
    )

    state = _state()
    state["pdf_ingested"] = True
    state["user_id"] = "test-user"
    state["retrieval_document_ids"] = ["doc-1"]

    result = SupervisorAgent().run(state)

    assert result["status"] == "completed"
    assert result["workflow_plan"] == FULL_PLAN
    assert result["workflow_index"] == len(FULL_PLAN)
    assert result["next_agent"] == "__end__"
    assert result["canonical_smiles"] == "CCO"
    assert result["retrieved_context"]
    assert result["human_feedback"]["decision"] == "approve"
    assert result["prediction"] == "CC=O"
    assert result["product_ranking"]["total_eligible"] == 1
    assert result["product_ranking"]["candidates"][0]["smiles"] == "CC=O"
    assert result["product_ranking_version"] == "1.0.0"
    assert result["validation_results"]["product_validation"] is True
    assert result["explanation_report"] == "Final explanation report"
