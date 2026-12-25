"""Backend golden-dataset comparison preparation (inert until independent artifacts arrive).

Loads the 15-reaction golden dataset and the 24 December backend full golden
evaluation results, then applies the existing ProductRanker (no logic changes)
to each reaction's candidates. Emits a machine-readable, reaction-ID-aligned
baseline that can later be compared candidate-by-candidate against an
independent evaluation file.

Does NOT:
  * modify model weights, ranking logic, verifier logic, or the dataset
  * locate or read independent evaluation files
  * run the differential comparison unless an independent path is supplied

Run:
    py -3.11 scripts/golden_comparison_prep.py
    # baseline only (no independent file available yet)

    py -3.11 scripts/golden_comparison_prep.py --independent path/to/independent.json
    # baseline + differential report once independent artifacts are supplied
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agents.product_ranker import rank_candidates  # noqa: E402  (existing logic only)

GOLDEN = ROOT / "tests" / "golden_dataset" / "reactions.json"
BACKEND_EVAL = ROOT / "test-results" / "phase2_full_golden_evaluation" / "full_golden_evaluation.json"
OUT_DIR = ROOT / "test-results" / "golden_comparison"
BASELINE_OUT = OUT_DIR / "golden_comparison_baseline.json"
DIFF_OUT = OUT_DIR / "golden_comparison_differential.json"


def _canonical(smiles: Any) -> str | None:
    if not isinstance(smiles, str) or not smiles.strip():
        return None
    from rdkit import Chem  # local import to keep module import light

    mol = Chem.MolFromSmiles(smiles)
    if mol is None:
        return None
    return Chem.MolToSmiles(mol, isomericSmiles=True)


def build_conditions(record: dict[str, Any]) -> dict[str, Any]:
    conditions = dict(record.get("conditions") or {})
    for key in ("reagents", "catalysts", "solvents"):
        val = record.get(key)
        if isinstance(val, list) and val:
            conditions[key] = list(val)
    return conditions


def _build_state(golden_record: dict[str, Any], eval_row: dict[str, Any]) -> dict[str, Any]:
    """Construct the state ProductRanker expects, from golden + eval data.

    retrieved_context is intentionally empty: the 24 Dec Phase 2 full golden
    evaluation ran direct ReactionT5v2 inference without RAG retrieval, so the
    literature-support factor is treated as unavailable (weight redistributed)
    by the existing ranker. This mirrors what actually ran.
    """
    reactants_list = golden_record.get("canonical_reactant_smiles") or golden_record.get("reactant_smiles") or []
    reactants = ".".join(str(r).strip() for r in reactants_list if str(r).strip())

    candidates = eval_row.get("candidates") or []
    cand_val = eval_row.get("candidate_validation") or {}

    return {
        "user_query": f"Predict the product of reaction: {reactants}",
        "task_type": "prediction",
        "smiles": reactants,
        "canonical_smiles": reactants,
        "conditions": build_conditions(golden_record),
        "mechanism": golden_record.get("mechanism"),
        "retrieved_context": [],
        "prediction_metadata": {
            "model": eval_row.get("model"),
            "version": None,
            "model_reactants": reactants,
            "candidates": candidates,
            "selected_model_rank": eval_row.get("selected_rank"),
            "selected_model_score": eval_row.get("selected_score"),
            "selected_smiles": eval_row.get("selected_smiles"),
            "selected_canonical_smiles": eval_row.get("selected_canonical"),
            "candidate_validation": cand_val,
        },
    }


def _candidate_summary(cand: dict[str, Any]) -> dict[str, Any]:
    return {
        "model_rank": cand.get("model_rank"),
        "smiles": cand.get("smiles"),
        "model_score": cand.get("model_score"),
        "canonical_smiles": cand.get("canonical_smiles"),
        "chemical_valid": cand.get("chemical_valid"),
        "rejected": cand.get("rejected"),
        "is_duplicate": cand.get("is_duplicate"),
        "duplicate_of_rank": cand.get("duplicate_of_rank"),
    }


def _ranked_candidate_summary(cand: dict[str, Any]) -> dict[str, Any]:
    return {
        "rank_position": cand.get("rank_position"),
        "model_rank": cand.get("model_rank"),
        "smiles": cand.get("smiles"),
        "canonical_smiles": cand.get("canonical_smiles"),
        "model_score": cand.get("model_score"),
        "final_score": cand.get("final_score"),
        "factor_scores": cand.get("factor_scores"),
        "chemical_valid": cand.get("chemical_valid"),
        "rejected": cand.get("rejected"),
        "is_duplicate": cand.get("is_duplicate"),
    }


def _normalise_independent_file(path: Path) -> dict[str, dict[str, Any]]:
    """Best-effort normalisation of an independent evaluation file into
    {reaction_id: record}. Supports several shapes without knowing the exact
    schema ahead of time."""
    raw = json.loads(path.read_text(encoding="utf-8"))

    records: list[dict[str, Any]] = []
    if isinstance(raw, dict):
        # Common wrappers
        for key in ("results", "reactions", "entries", "data"):
            val = raw.get(key)
            if isinstance(val, list):
                records = val
                break
        if not records:
            # Maybe top-level keyed by reaction id
            if all(isinstance(v, dict) for v in raw.values()):
                records = list(raw.values())
            elif isinstance(raw, dict) and "reaction_id" in raw:
                records = [raw]
    elif isinstance(raw, list):
        records = raw

    out: dict[str, dict[str, Any]] = {}
    for rec in records:
        if not isinstance(rec, dict):
            continue
        rid = rec.get("reaction_id") or rec.get("id") or rec.get("reactionId")
        if rid:
            out[str(rid)] = rec
    return out


def _candidates_from_independent(rec: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract candidate list from an independent record (best effort)."""
    for key in ("candidates", "candidate_accuracy", "predictions", "products"):
        val = rec.get(key)
        if isinstance(val, list):
            return val
    # Maybe nested under results[0].candidates
    for key in ("result", "results", "evaluation"):
        val = rec.get(key)
        if isinstance(val, dict):
            for sub in ("candidates", "candidate_accuracy", "predictions"):
                if isinstance(val.get(sub), list):
                    return val[sub]
    return []


def _selected_from_independent(rec: dict[str, Any]) -> dict[str, Any] | None:
    for key in ("selected", "selected_candidate", "prediction", "chosen"):
        val = rec.get(key)
        if isinstance(val, dict):
            return val
    # candidate_validation style
    cv = rec.get("candidate_validation")
    if isinstance(cv, dict):
        return {
            "model_rank": cv.get("selected_model_rank"),
            "smiles": cv.get("selected_smiles"),
            "canonical_smiles": cv.get("selected_canonical_smiles"),
        }
    return None


def _rank1_from_independent(rec: dict[str, Any]) -> dict[str, Any] | None:
    pr = rec.get("product_ranker") or rec.get("product_ranking")
    if isinstance(pr, dict):
        ranked = pr.get("ranked_candidates") or pr.get("candidates") or []
        if isinstance(ranked, list) and ranked:
            return ranked[0]
    return None


def generate_baseline() -> dict[str, Any]:
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    backend = json.loads(BACKEND_EVAL.read_text(encoding="utf-8"))
    backend_by_id = {str(r["reaction_id"]): r for r in backend.get("results", [])}

    reactions: list[dict[str, Any]] = []
    for rec in golden:
        if not isinstance(rec, dict):
            continue
        rid = str(rec.get("reaction_id"))
        eval_row = backend_by_id.get(rid)
        if eval_row is None:
            continue

        state = _build_state(rec, eval_row)
        ranking = rank_candidates(state)  # existing logic, read-only

        ranked = ranking.get("candidates") or []
        excluded = ranking.get("excluded_candidates") or []
        rank1 = ranked[0] if ranked else None

        metadata = state["prediction_metadata"]
        candidates = metadata.get("candidates") or []
        cv = metadata.get("candidate_validation") or {}

        phase2_selected_canonical = metadata.get("selected_canonical_smiles")
        rank1_canonical = rank1.get("canonical_smiles") if rank1 else None

        reactions.append({
            "reaction_id": rid,
            "index": eval_row.get("index"),
            "reaction_type": rec.get("reaction_type"),
            "reactants": state["smiles"],
            "expected_product_raw": rec.get("product_smiles"),
            "expected_canonical": rec.get("canonical_product_smiles") or _canonical(rec.get("product_smiles")),
            "mechanism": rec.get("mechanism"),
            "conditions": rec.get("conditions"),
            "inference_ms": eval_row.get("inference_ms"),
            "raw_candidates": [_candidate_summary(c) for c in candidates],
            "post_validation": {
                "total_candidates": cv.get("total_candidates", len(candidates)),
                "valid_count": cv.get("valid_candidate_count"),
                "invalid_count": cv.get("invalid_candidate_count"),
                "duplicate_count": cv.get("duplicate_candidate_count"),
                "invalid_candidate_ranks": cv.get("invalid_candidate_ranks"),
                "duplicate_candidate_ranks": cv.get("duplicate_candidate_ranks"),
                "selected_model_rank": metadata.get("selected_model_rank"),
                "selected_model_score": metadata.get("selected_model_score"),
                "selected_smiles": metadata.get("selected_smiles"),
                "selected_canonical_smiles": metadata.get("selected_canonical_smiles"),
            },
            "product_ranker": {
                "ranking_method": ranking.get("ranking_method"),
                "ranking_version": ranking.get("ranking_version"),
                "adjusted_weights": ranking.get("adjusted_weights"),
                "factor_availability": ranking.get("factor_availability"),
                "total_eligible": ranking.get("total_eligible"),
                "total_excluded": ranking.get("total_excluded"),
                "ranked_candidates": [_ranked_candidate_summary(c) for c in ranked],
                "excluded_candidates": excluded,
                "selected_by_ranker": {
                    "rank_position": rank1.get("rank_position"),
                    "model_rank": rank1.get("model_rank"),
                    "smiles": rank1.get("smiles"),
                    "canonical_smiles": rank1.get("canonical_smiles"),
                    "final_score": rank1.get("final_score"),
                } if rank1 else None,
            },
            "final_workflow_output": {
                # Verifier validates state["prediction"], which is the Phase 2
                # selected candidate. ProductRanker does not override it.
                "phase2_selected_canonical": phase2_selected_canonical,
                "product_ranker_rank1_canonical": rank1_canonical,
                "agree": bool(phase2_selected_canonical and rank1_canonical
                              and phase2_selected_canonical == rank1_canonical),
            },
        })

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source": "backend Phase 2 full golden evaluation + existing ProductRanker ranking",
        "golden_dataset": str(GOLDEN),
        "backend_evaluation": str(BACKEND_EVAL),
        "note": ("retrieved_context is empty because the 24 Dec Phase 2 run used direct "
                 "model inference without RAG; literature-support weight is redistributed by "
                 "the existing ranker. ProductRanker does not modify model weights, ranking "
                 "logic, verifier logic, or the dataset."),
        "reactions": reactions,
        "summary": {
            "total_reactions": len(reactions),
            "rank1_agrees_with_phase2_selection": sum(1 for r in reactions if r["final_workflow_output"]["agree"]),
        },
    }


def compare(independent_path: Path, baseline: dict[str, Any]) -> dict[str, Any]:
    """Differential comparison: align by reaction ID, compare candidate by candidate."""
    indep_by_id = _normalise_independent_file(independent_path)
    baseline_by_id = {r["reaction_id"]: r for r in baseline["reactions"]}

    diverged = []
    matched = 0
    missing_independent = []
    missing_baseline = []

    for rid, brec in baseline_by_id.items():
        irec = indep_by_id.get(rid)
        if irec is None:
            missing_independent.append(rid)
            continue

        bcands = brec["raw_candidates"]
        icands = _candidates_from_independent(irec)

        # Candidate-by-candidate comparison keyed by model_rank.
        b_by_rank = {str(c.get("model_rank")): c for c in bcands}
        i_by_rank = {str(c.get("model_rank")): c for c in icands}

        all_ranks = sorted(set(b_by_rank) | set(i_by_rank), key=lambda x: (int(x) if str(x).isdigit() else 9999, x))
        cand_divergences = []
        for rank in all_ranks:
            b = b_by_rank.get(rank)
            i = i_by_rank.get(rank)
            entry = {"model_rank": rank}
            if b is None:
                entry["status"] = "only_in_independent"
                entry["independent"] = i
            elif i is None:
                entry["status"] = "only_in_backend"
                entry["backend"] = b
            else:
                fields = ("smiles", "canonical_smiles", "model_score", "chemical_valid", "rejected", "is_duplicate", "duplicate_of_rank")
                diffs = {f: (b.get(f), i.get(f)) for f in fields if b.get(f) != i.get(f)}
                if diffs:
                    entry["status"] = "diverged"
                    entry["differences"] = diffs
                    entry["backend"] = b
                    entry["independent"] = i
                else:
                    entry["status"] = "matched"
            if entry["status"] != "matched":
                cand_divergences.append(entry)

        b_sel = brec["post_validation"]["selected_model_rank"]
        i_sel = (_selected_from_independent(irec) or {}).get("model_rank")
        sel_diverged = (b_sel != i_sel)

        b_rank1 = (brec["product_ranker"].get("selected_by_ranker") or {}).get("canonical_smiles")
        i_rank1 = (_rank1_from_independent(irec) or {}).get("canonical_smiles")
        rank1_diverged = (b_rank1 != i_rank1)

        if cand_divergences or sel_diverged or rank1_diverged:
            diverged.append({
                "reaction_id": rid,
                "candidate_divergences": cand_divergences,
                "selected_diverged": sel_diverged,
                "backend_selected_model_rank": b_sel,
                "independent_selected_model_rank": i_sel,
                "product_ranker_rank1_diverged": rank1_diverged,
                "backend_product_ranker_rank1_canonical": b_rank1,
                "independent_product_ranker_rank1_canonical": i_rank1,
            })
        else:
            matched += 1

    for rid in indep_by_id:
        if rid not in baseline_by_id:
            missing_baseline.append(rid)

    return {
        "independent_file": str(independent_path),
        "compared_at": datetime.now(timezone.utc).isoformat(),
        "baseline_reactions": len(baseline_by_id),
        "independent_reactions": len(indep_by_id),
        "matched": matched,
        "diverged": len(diverged),
        "missing_in_independent": missing_independent,
        "missing_in_baseline": missing_baseline,
        "divergences": diverged,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Prepare backend golden comparison data.")
    parser.add_argument("--independent", type=Path, default=None,
                        help="Path to independent evaluation file (optional; produces differential report once supplied)")
    args = parser.parse_args()

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    baseline = generate_baseline()
    BASELINE_OUT.write_text(json.dumps(baseline, indent=2, default=str), encoding="utf-8")

    print(f"Baseline reactions: {baseline['summary']['total_reactions']}")
    print(f"Rank-1 agrees with Phase 2 selection: {baseline['summary']['rank1_agrees_with_phase2_selection']}")
    print(f"Wrote baseline: {BASELINE_OUT}")

    if args.independent:
        if not args.independent.exists():
            print(f"Independent file not found: {args.independent}", file=sys.stderr)
            return 1
        diff = compare(args.independent, baseline)
        DIFF_OUT.write_text(json.dumps(diff, indent=2, default=str), encoding="utf-8")
        print(f"Diverged reactions: {diff['diverged']} / matched: {diff['matched']}")
        print(f"Missing in independent: {diff['missing_in_independent']}")
        print(f"Missing in baseline: {diff['missing_in_baseline']}")
        print(f"Wrote differential: {DIFF_OUT}")
    else:
        print("No --independent supplied; differential report deferred until artifacts are provided.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
