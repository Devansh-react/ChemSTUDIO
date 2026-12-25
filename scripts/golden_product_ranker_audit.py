"""Golden-dataset ProductRanker workflow audit.

Runs the real agent chain (validator -> retriever -> pre_review -> predictor ->
product_ranker_agent -> verifier) for every reaction in the 15-reaction golden
dataset and records the canonical SMILES at each stage so we can determine
which candidate ProductRanker/Verifier select and what becomes the final
prediction.

The verifier now consumes ``state["product_ranking"]``, verifies ranked
candidates in ranking order, and promotes the highest-ranked passing candidate
to ``state["prediction"]``. Failures preserve the original prediction with an
explicit unverified status.

Does NOT modify model weights, ranking formulas, verifier validation rules,
ReactionT5v2, API contracts, or the dataset.

Run:
    py -3.11 scripts/golden_product_ranker_audit.py
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

# ReactionPredictor routes to the live T5v2 service only when this is configured.
os.environ.setdefault("REACTION_T5V2_ENDPOINT", "http://127.0.0.1:8000")

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agents.product_ranker_agent import product_ranker_agent  # noqa: E402
from agents.predictor import predict_reaction  # noqa: E402
from agents.verifier import verifier_agent  # noqa: E402
from agents.pre_review import pre_review_agent  # noqa: E402
from agents.retriever import retriever_agent  # noqa: E402
from agents.validator import validate_agent  # noqa: E402
from tools.chemistry.RDKit_tool import validate_smiles  # noqa: E402

GOLDEN = ROOT / "tests" / "golden_dataset" / "reactions.json"
OUT = ROOT / "test-results" / "golden_product_ranker_audit.json"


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
        "workflow_plan": ["validator", "retriever", "pre_review", "predictor", "product_ranker", "verifier", "explainer"],
        "workflow_index": 0,
        "next_agent": "validator",
    }


def run_chain(
    state: dict[str, Any], expected_canonical: str | None = None
) -> dict[str, Any]:
    stages: dict[str, Any] = {}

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
    out = predict_reaction(state)
    state.update(out)
    pm = state.get("prediction_metadata") or {}
    candidates = pm.get("candidates") or []
    model_top1 = canon(candidates[0]["smiles"]) if candidates else None
    postval_sel = pm.get("selected_canonical_smiles")
    stages["after_predictor"] = {
        "prediction": state.get("prediction"),
        "prediction_canonical": canon(state.get("prediction") or ""),
        "model_top1_canonical": model_top1,
        "post_validation_selection_canonical": postval_sel,
        "num_candidates": len(candidates),
        "status": state.get("status"),
        "candidate_model_ranks": [c.get("model_rank") for c in candidates],
        "candidate_canonicals": [canon(c.get("smiles") or "") for c in candidates],
        "candidate_valid_flags": [c.get("chemical_valid") for c in candidates],
        "candidate_dup_flags": [c.get("is_duplicate") for c in candidates],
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

    # 7. Explainer (does not change prediction - confirmed by code inspection;
    #    not invoked here to avoid an extra external LLM call)
    final_canonical = canon(state.get("prediction") or "")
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
    }

    return {"stages": stages}


def main() -> int:
    data = json.loads(GOLDEN.read_text(encoding="utf-8"))
    records = [r for r in data if isinstance(r, dict)]
    results = []
    for i, rec in enumerate(records, start=1):
        rid = rec.get("reaction_id")
        print(f"[{i:2d}/{len(records)}] {rid} ... ", end="", flush=True)
        try:
            state = build_initial_state(rec)
            chain = run_chain(state, rec.get("canonical_product_smiles"))
            results.append({
                "reaction_id": rid,
                "expected_canonical": rec.get("canonical_product_smiles"),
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
                f"| matches_ranker={f['matches_ranker_top1']} | matches_postval={f['matches_post_validation_selection']}"
            )
        except Exception as exc:  # record, do not abort the whole audit
            print(f"ERROR: {type(exc).__name__}: {exc}")
            results.append({"reaction_id": rec.get("reaction_id"), "error": f"{type(exc).__name__}: {exc}"})

    summary = {
        "total": len(results),
        "matches_ranker_top1": sum(1 for r in results if r.get("stages", {}).get("final", {}).get("matches_ranker_top1")),
        "matches_post_validation_selection": sum(
            1 for r in results if r.get("stages", {}).get("final", {}).get("matches_post_validation_selection")
        ),
        "matches_model_top1": sum(
            1 for r in results if r.get("stages", {}).get("final", {}).get("matches_model_top1")
        ),
        "matches_expected_canonical": sum(
            1 for r in results if r.get("stages", {}).get("final", {}).get("matches_expected_canonical")
        ),
        "verified": sum(
            1 for r in results if r.get("stages", {}).get("final", {}).get("verification_status") == "verified"
        ),
        "unverified_fallbacks": sum(
            1 for r in results if r.get("stages", {}).get("final", {}).get("fallback_used")
        ),
        "selection_modes": {
            mode: sum(
                1 for r in results
                if r.get("stages", {}).get("after_verifier", {}).get("selection_mode") == mode
            )
            for mode in sorted({
                str(r.get("stages", {}).get("after_verifier", {}).get("selection_mode"))
                for r in results
                if r.get("stages")
            })
        },
    }
    OUT.write_text(json.dumps({"summary": summary, "results": results}, indent=2, default=str), encoding="utf-8")
    print()
    print("=== SUMMARY ===")
    print(json.dumps(summary, indent=2))
    print(f"Wrote {OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
