"""Golden-dataset final prototype workflow audit.

Runs the real final agent chain (validator -> retriever -> pre_review ->
predictor -> product_ranker_agent -> verifier -> mechanism_inference ->
confidence_assessment) for every reaction in the 15-reaction golden dataset and
records the canonical SMILES, verification status, mechanism inference,
non-probabilistic confidence assessment, and latency at each stage.

The verifier consumes ``state["product_ranking"]``, verifies ranked candidates
in ranking order, and promotes the highest-ranked passing candidate to
``state["prediction"]``. Failures preserve the original prediction with an
explicit unverified status.

Does NOT modify model weights, ranking formulas, verifier validation rules,
ReactionT5v2, API contracts, or the dataset.

Run:
    py -3.11 scripts/golden_product_ranker_audit.py
"""
from __future__ import annotations

import json
import os
import statistics
import sys
import time
from pathlib import Path
from typing import Any

# ReactionPredictor routes to the live T5v2 service only when this is configured.
os.environ.setdefault("REACTION_T5V2_ENDPOINT", "http://127.0.0.1:8000")

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agents.confidence_assessment import confidence_assessment_agent  # noqa: E402
from agents.mechanism_inference import mechanism_inference_agent  # noqa: E402
from agents.product_ranker_agent import product_ranker_agent  # noqa: E402
from agents.predictor import predict_reaction  # noqa: E402
from agents.verifier import verifier_agent  # noqa: E402
from agents.pre_review import pre_review_agent  # noqa: E402
from agents.retriever import retriever_agent  # noqa: E402
from agents.validator import validate_agent  # noqa: E402
from tools.chemistry.RDKit_tool import validate_smiles  # noqa: E402

GOLDEN = ROOT / "tests" / "golden_dataset" / "reactions.json"
OUT = ROOT / "test-results" / "final_golden_audit.json"


def canon(smiles: Any) -> str | None:
    if not isinstance(smiles, str) or not smiles.strip():
        return None
    res = validate_smiles(smiles)
    return res.get("canonical_smiles") if res.get("is_valid") else None


def build_initial_state(record: dict[str, Any]) -> dict[str, Any]:
    reactants_list = record.get("canonical_reactant_smiles") or record.get("reactant_smiles") or []
    reactants = ".".join(str(r).strip() for r in reactants_list if str(r).strip())
    conditions = dict(record.get("conditions") or {})
    for key in ("reagents", "catalysts", "solvents"):
        val = record.get(key)
        if isinstance(val, list) and val:
            conditions[key] = list(val)
    return {
        "user_query": f"Predict the product of reaction: {reactants}",
        "task_type": "prediction",
        "smiles": reactants,
        "canonical_smiles": reactants,
        "conditions": conditions,
        "mechanism": record.get("mechanism"),
        "uploaded_docs": [],
        "user_id": None,
        "document_ids": [],
        "retrieval_document_ids": [],
        "pdf_ingested": False,
        "external_doc_available": False,
        "retrieved_context": [],
        "ingestion_results": [],
        "prediction": None,
        "confidence": None,
        "prediction_metadata": None,
        "validation_results": {},
        "validation_scores": {},
        "human_feedback": {"mode": "pre_prediction", "decision": "approve", "comment": "", "edited_fields": {}},
        "explanation_report": None,
        "warnings": [],
        "retry_count": {"predictor": 0, "retriever": 0, "verifier": 0, "workflow": 0},
        "status": "initialized",
        "current_agent": "supervisor",
        "workflow_error": None,
        "messages": [],
        "skip_human_review": True,
        "workflow_plan": [
            "validator",
            "retriever",
            "pre_review",
            "predictor",
            "product_ranker",
            "verifier",
            "mechanism_inference",
            "confidence_assessment",
            "explainer",
        ],
        "workflow_index": 0,
        "next_agent": "validator",
    }


def run_chain(
    state: dict[str, Any],
    expected_canonical: str | None = None,
    expected_raw: str | None = None,
) -> dict[str, Any]:
    stages: dict[str, Any] = {}
    chain_started = time.perf_counter()

    # 1. Validator
    out = validate_agent(state)
    state.update(out)
    stages["after_validator"] = {"canonical_smiles": state.get("canonical_smiles"), "status": state.get("status")}

    # 2. Retriever (pdf_ingested=False -> returns quickly, no DB)
    out = retriever_agent(state)
    state.update(out)
    stages["after_retriever"] = {
        "retrieved_context_count": len(state.get("retrieved_context") or []),
        "status": state.get("status"),
    }

    # 3. Pre-review (auto-approves via skip_human_review)
    out = pre_review_agent(state)
    state.update(out)
    stages["after_pre_review"] = {"status": state.get("status")}

    # 4. Predictor (real ReactionT5v2 inference via live service)
    predictor_started = time.perf_counter()
    out = predict_reaction(state)
    predictor_ms = round((time.perf_counter() - predictor_started) * 1000, 1)
    state.update(out)
    pm = state.get("prediction_metadata") or {}
    candidates = pm.get("candidates") or []
    ordered_candidates = sorted(
        [c for c in candidates if isinstance(c, dict)],
        key=lambda c: (
            c.get("model_rank")
            if isinstance(c.get("model_rank"), int)
            and not isinstance(c.get("model_rank"), bool)
            else 999
        ),
    )
    ordered_canonicals = [canon(c.get("smiles") or "") for c in ordered_candidates]
    model_top1 = ordered_canonicals[0] if ordered_canonicals else None
    model_top1_smiles = (
        ordered_candidates[0].get("smiles") if ordered_candidates else None
    )
    postval_sel = pm.get("selected_canonical_smiles")
    top1_is_expected = bool(
        expected_canonical and model_top1 == expected_canonical
    )
    top3_is_expected = bool(
        expected_canonical
        and any(c == expected_canonical for c in ordered_canonicals[:3])
    )
    top5_is_expected = bool(
        expected_canonical
        and any(c == expected_canonical for c in ordered_canonicals[:5])
    )
    stages["after_predictor"] = {
        "prediction": state.get("prediction"),
        "prediction_canonical": canon(state.get("prediction") or ""),
        "model_top1_canonical": model_top1,
        "model_top1_exact_expected": bool(
            expected_raw and model_top1_smiles == expected_raw
        ),
        "model_top1_matches_expected": top1_is_expected,
        "model_top3_matches_expected": top3_is_expected,
        "model_top5_matches_expected": top5_is_expected,
        "post_validation_selection_canonical": postval_sel,
        "num_candidates": len(candidates),
        "status": state.get("status"),
        "candidate_model_ranks": [c.get("model_rank") for c in ordered_candidates],
        "candidate_canonicals": ordered_canonicals,
        "candidate_valid_flags": [c.get("chemical_valid") for c in ordered_candidates],
        "candidate_dup_flags": [c.get("is_duplicate") for c in ordered_candidates],
        "predictor_ms": predictor_ms,
    }

    # 5. ProductRanker agent (real ranking)
    out = product_ranker_agent(state)
    state.update(out)
    pr = state.get("product_ranking") or {}
    ranked = pr.get("candidates") or []
    ranker_top1 = ranked[0].get("canonical_smiles") if ranked else None
    ranker_top1_rankpos = ranked[0].get("rank_position") if ranked else None
    stages["after_product_ranker"] = {
        "product_ranking_present": bool(pr),
        "ranker_method": pr.get("ranking_method"),
        "ranker_version": pr.get("ranking_version"),
        "total_eligible": pr.get("total_eligible"),
        "total_excluded": pr.get("total_excluded"),
        "ranker_top1_canonical": ranker_top1,
        "ranker_top1_rank_position": ranker_top1_rankpos,
        "ranker_top1_model_rank": (ranked[0].get("model_rank") if ranked else None),
        "prediction_unchanged_by_ranker": state.get("prediction"),
        "status": state.get("status"),
    }

    # Record verifier INPUT (what verifier receives as state["prediction"])
    verifier_input_canonical = canon(state.get("prediction") or "")

    # 6. Verifier (resilient to LLM unavailability; selects ranked candidate)
    out = verifier_agent(state)
    state.update(out)
    selected_candidate = state.get("selected_candidate") or {}
    selection_metadata = state.get("selection_metadata") or {}
    verification_metadata = state.get("verification_metadata") or {}
    stages["after_verifier"] = {
        "verifier_input_prediction_canonical": verifier_input_canonical,
        "validation_results": state.get("validation_results"),
        "validation_scores": state.get("validation_scores"),
        "status": state.get("status"),
        "verification_status": state.get("verification_status"),
        "prediction_after_verifier": state.get("prediction"),
        "prediction_after_verifier_canonical": canon(state.get("prediction") or ""),
        "original_prediction": state.get("original_prediction"),
        "original_prediction_canonical": canon(state.get("original_prediction") or ""),
        "selected_candidate_model_rank": selected_candidate.get("model_rank"),
        "selected_candidate_rank_position": selected_candidate.get("rank_position"),
        "selected_candidate_canonical": selected_candidate.get("canonical_smiles"),
        "selection_mode": selection_metadata.get("selection_mode"),
        "fallback_used": selection_metadata.get("fallback_used"),
        "fallback_reason": selection_metadata.get("fallback_reason"),
        "candidate_attempts": selection_metadata.get("candidate_attempts"),
        "verification_mode": verification_metadata.get("mode"),
        "verification_fallback_used": verification_metadata.get("fallback_used"),
        "verification_error": verification_metadata.get("verification_error"),
    }

    # 7. Mechanism inference (inference only, not validation)
    out = mechanism_inference_agent(state)
    state.update(out)
    mi = state.get("mechanism_inference") or {}
    stages["after_mechanism_inference"] = {
        "mechanism": mi.get("mechanism"),
        "confidence_level": mi.get("confidence_level"),
        "inference_only": mi.get("inference_only"),
        "not_validation": mi.get("not_validation"),
        "evidence_count": len(mi.get("evidence") or []),
        "evidence": mi.get("evidence"),
        "reasoning": mi.get("reasoning"),
        "candidate_scores": mi.get("candidate_scores"),
        "factors": mi.get("factors"),
        "user_hint": mi.get("user_hint"),
        "hint_agreement": mi.get("hint_agreement"),
        "status": state.get("status"),
    }

    # 8. Confidence assessment (non-probabilistic)
    out = confidence_assessment_agent(state)
    state.update(out)
    ca = state.get("confidence_assessment") or {}
    stages["after_confidence_assessment"] = {
        "confidence_level": ca.get("confidence_level"),
        "raw_index": ca.get("raw_index"),
        "calibrated_probability": ca.get("calibrated_probability"),
        "not_a_probability": ca.get("not_a_probability"),
        "signal_scores": ca.get("signal_scores"),
        "weights": ca.get("weights"),
        "score_spread": ca.get("score_spread"),
        "score_spread_indicator": ca.get("score_spread_indicator"),
        "uncertainty_indicators": ca.get("uncertainty_indicators"),
        "ranker_source": ca.get("ranker_source"),
        "model_source": ca.get("model_source"),
        "mechanism_inference_level": ca.get("mechanism_inference_level"),
        "status": state.get("status"),
    }

    # 9. Explainer (does not change prediction; not invoked here to avoid an
    #    extra external LLM call during the deterministic audit)
    total_ms = round((time.perf_counter() - chain_started) * 1000, 1)
    final_canonical = canon(state.get("prediction") or "")
    stages["timing"] = {
        "predictor_ms": predictor_ms,
        "workflow_chain_ms": total_ms,
    }
    stages["final"] = {
        "final_api_prediction": state.get("prediction"),
        "final_api_prediction_canonical": final_canonical,
        "matches_ranker_top1": bool(
            final_canonical == ranker_top1 and ranker_top1 is not None
        ),
        "matches_post_validation_selection": bool(
            final_canonical == postval_sel and postval_sel is not None
        ),
        "matches_model_top1": bool(
            final_canonical == model_top1 and model_top1 is not None
        ),
        "matches_expected_canonical": bool(
            final_canonical == expected_canonical
            and expected_canonical is not None
        ),
        "verification_status": state.get("verification_status"),
        "product_validation": (
            (state.get("validation_results") or {}).get("product_validation")
        ),
        "fallback_used": selection_metadata.get("fallback_used"),
        "mechanism_inferred": mi.get("mechanism"),
        "mechanism_inference_confidence": mi.get("confidence_level"),
        "mechanism_inference_only": mi.get("inference_only"),
        "mechanism_not_validation": mi.get("not_validation"),
        "confidence_level": ca.get("confidence_level"),
        "confidence_raw_index": ca.get("raw_index"),
        "confidence_calibrated_probability": ca.get("calibrated_probability"),
        "confidence_not_a_probability": ca.get("not_a_probability"),
    }

    return {"stages": stages}


def _mean_median_min_max(values: list[float]) -> dict[str, float | None]:
    if not values:
        return {"mean": None, "median": None, "min": None, "max": None}
    return {
        "mean": round(statistics.mean(values), 1),
        "median": round(statistics.median(values), 1),
        "min": round(min(values), 1),
        "max": round(max(values), 1),
    }


def main() -> int:
    data = json.loads(GOLDEN.read_text(encoding="utf-8"))
    records = [r for r in data if isinstance(r, dict)]
    results = []
    for i, rec in enumerate(records, start=1):
        rid = rec.get("reaction_id")
        print(f"[{i:2d}/{len(records)}] {rid} ... ", end="", flush=True)
        try:
            state = build_initial_state(rec)
            chain = run_chain(
                state,
                rec.get("canonical_product_smiles"),
                rec.get("product_smiles"),
            )
            results.append({
                "reaction_id": rid,
                "expected_canonical": rec.get("canonical_product_smiles"),
                "expected_product_raw": rec.get("product_smiles"),
                **chain,
            })
            f = chain["stages"]["final"]
            ap = chain["stages"]["after_predictor"]
            pr = chain["stages"]["after_product_ranker"]
            print(
                f"OK | model_top1={ap['model_top1_canonical']} "
                f"| postval_sel={ap['post_validation_selection_canonical']} "
                f"| ranker_top1={pr['ranker_top1_canonical']} "
                f"| final={f['final_api_prediction_canonical']} "
                f"| verified={f['verification_status']} "
                f"| mech={f['mechanism_inferred']} "
                f"| conf={f['confidence_level']} "
                f"| matches_ranker={f['matches_ranker_top1']} "
                f"| matches_postval={f['matches_post_validation_selection']} "
                f"| predictors_ms={ap['predictor_ms']}"
            )
        except Exception as exc:  # record, do not abort the whole audit
            print(f"ERROR: {type(exc).__name__}: {exc}")
            results.append({
                "reaction_id": rec.get("reaction_id"),
                "error": f"{type(exc).__name__}: {exc}",
            })

    completed = [r for r in results if isinstance(r.get("stages"), dict)]

    def _final(r: dict) -> dict:
        return (r.get("stages") or {}).get("final", {}) or {}

    def _predictor(r: dict) -> dict:
        return (r.get("stages") or {}).get("after_predictor", {}) or {}

    def _verifier(r: dict) -> dict:
        return (r.get("stages") or {}).get("after_verifier", {}) or {}

    def _rate(numerator: int, denominator: int) -> float:
        return round(numerator / denominator, 4) if denominator else 0.0

    total_candidates = sum(
        int(_predictor(r).get("num_candidates") or 0) for r in completed
    )
    valid_candidates = sum(
        sum(1 for flag in (_predictor(r).get("candidate_valid_flags") or []) if flag is True)
        for r in completed
    )
    invalid_candidates = sum(
        sum(1 for flag in (_predictor(r).get("candidate_valid_flags") or []) if flag is not True)
        for r in completed
    )
    duplicate_candidates = sum(
        sum(1 for flag in (_predictor(r).get("candidate_dup_flags") or []) if flag is True)
        for r in completed
    )

    model_top1_correct = sum(
        1 for r in completed if _predictor(r).get("model_top1_matches_expected")
    )
    model_top3_correct = sum(
        1 for r in completed if _predictor(r).get("model_top3_matches_expected")
    )
    model_top5_correct = sum(
        1 for r in completed if _predictor(r).get("model_top5_matches_expected")
    )
    model_top1_exact = sum(
        1 for r in completed if _predictor(r).get("model_top1_exact_expected")
    )
    final_correct = sum(
        1 for r in completed if _final(r).get("matches_expected_canonical")
    )

    predictor_times = [
        float((r.get("stages") or {}).get("timing", {}).get("predictor_ms"))
        for r in completed
        if (r.get("stages") or {}).get("timing", {}).get("predictor_ms") is not None
    ]
    chain_times = [
        float((r.get("stages") or {}).get("timing", {}).get("workflow_chain_ms"))
        for r in completed
        if (r.get("stages") or {}).get("timing", {}).get("workflow_chain_ms") is not None
    ]

    mechanism_counts: dict[str, int] = {}
    confidence_counts: dict[str, int] = {}
    verification_counts: dict[str, int] = {}
    for r in completed:
        final = _final(r)
        for key, bucket in (
            ("mechanism_inferred", mechanism_counts),
            ("confidence_level", confidence_counts),
            ("verification_status", verification_counts),
        ):
            value = str(final.get(key))
            bucket[value] = bucket.get(value, 0) + 1

    calibrated_probability_leaks = sum(
        1
        for r in completed
        if _final(r).get("confidence_calibrated_probability") is not None
    )
    not_probability_flags = sum(
        1
        for r in completed
        if _final(r).get("confidence_not_a_probability") is True
    )
    ranker_agreement_with_phase2 = sum(
        1
        for r in completed
        if _final(r).get("matches_post_validation_selection")
    )

    summary = {
        "total": len(results),
        "completed": len(completed),
        "errors": len(results) - len(completed),
        "matches_ranker_top1": sum(
            1 for r in completed if _final(r).get("matches_ranker_top1")
        ),
        "matches_post_validation_selection": ranker_agreement_with_phase2,
        "matches_model_top1": sum(
            1 for r in completed if _final(r).get("matches_model_top1")
        ),
        "matches_expected_canonical": final_correct,
        "verified": sum(
            1 for r in completed if _final(r).get("verification_status") == "verified"
        ),
        "unverified_fallbacks": sum(
            1 for r in completed if _final(r).get("fallback_used")
        ),
        "selection_modes": {
            mode: sum(
                1 for r in completed
                if _verifier(r).get("selection_mode") == mode
            )
            for mode in sorted({
                str(_verifier(r).get("selection_mode"))
                for r in completed
            })
        },
        "model_metrics": {
            "top1_exact_accuracy": _rate(model_top1_exact, len(completed)),
            "top1_canonical_accuracy": _rate(model_top1_correct, len(completed)),
            "top3_canonical_accuracy": _rate(model_top3_correct, len(completed)),
            "top5_canonical_accuracy": _rate(model_top5_correct, len(completed)),
        },
        "final_canonical_accuracy": _rate(final_correct, len(completed)),
        "ranker_selection_matches_final_count": sum(
            1 for r in completed if _final(r).get("matches_ranker_top1")
        ),
        "candidate_totals": {
            "total_candidates": total_candidates,
            "valid_candidates": valid_candidates,
            "invalid_candidates": invalid_candidates,
            "duplicate_candidates": duplicate_candidates,
            "chemical_validity_rate": _rate(valid_candidates, total_candidates),
            "invalid_candidate_rate": _rate(invalid_candidates, total_candidates),
            "duplicate_candidate_rate": _rate(duplicate_candidates, total_candidates),
        },
        "latency_ms": {
            "predictor": _mean_median_min_max(predictor_times),
            "workflow_chain": _mean_median_min_max(chain_times),
        },
        "verification_status_counts": verification_counts,
        "mechanism_counts": mechanism_counts,
        "confidence_level_counts": confidence_counts,
        "confidence_calibrated_probability_leaks": calibrated_probability_leaks,
        "confidence_not_a_probability_true_count": not_probability_flags,
    }
    OUT.write_text(
        json.dumps(
            {
                "summary": summary,
                "results": results,
            },
            indent=2,
            default=str,
        ),
        encoding="utf-8",
    )
    print()
    print("=== SUMMARY ===")
    print(json.dumps(summary, indent=2))
    print(f"Wrote {OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
