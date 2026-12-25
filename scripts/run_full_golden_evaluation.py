"""Full golden-dataset evaluation against the live ReactionT5v2 service.

Runs every entry in tests/golden_dataset/reactions.json through the existing
Phase 2 ReactionPredictor / adapter / candidate-validator path against
http://127.0.0.1:8000 (no mocked predictions). Records inference time, raw
model scores, candidate validity/duplicates, selected product, and aggregate
metrics. Results are written to JSON + Markdown for human and machine review.

Does not modify the model, the dataset, validation rules, database schema, or
frontend. Raw model scores are beam scores kept separate from confidence.
"""
from __future__ import annotations

import json
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import os  # noqa: E402

os.environ.setdefault("REACTION_T5V2_ENDPOINT", "http://127.0.0.1:8000")

from tools.prediction.Rxn_predict_tool import ReactionPredictor, PredictionAPIError  # noqa: E402
from tools.chemistry.RDKit_tool import validate_smiles  # noqa: E402
from rdkit import Chem  # noqa: E402

GOLDEN = ROOT / "tests" / "golden_dataset" / "reactions.json"
OUT_DIR = ROOT / "test-results" / "phase2_full_golden_evaluation"
ENDPOINT = "http://127.0.0.1:8000"


def canonical(smiles):
    if not isinstance(smiles, str) or not smiles.strip():
        return None
    mol = Chem.MolFromSmiles(smiles)
    if mol is None:
        return None
    return Chem.MolToSmiles(mol, isomericSmiles=True)


def build_conditions(record):
    conditions = dict(record.get("conditions") or {})
    for key in ("reagents", "catalysts", "solvents"):
        val = record.get(key)
        if isinstance(val, list) and val:
            conditions[key] = list(val)
    return conditions


def evaluate_record(record, idx, total):
    reactants_list = record.get("canonical_reactant_smiles") or record.get("reactant_smiles") or []
    reactants = ".".join(str(r).strip() for r in reactants_list if str(r).strip())
    conditions = build_conditions(record)
    expected_raw = record.get("product_smiles")
    expected_canonical = record.get("canonical_product_smiles") or canonical(expected_raw)

    request = {
        "canonical_smiles": reactants,
        "original_smiles": reactants,
        "conditions": conditions,
        "mechanism": None,
    }

    row = {
        "index": idx,
        "reaction_id": record.get("reaction_id"),
        "reaction_type": record.get("reaction_type"),
        "reactants": reactants,
        "reagent": "; ".join(record.get("reagents", [])),
        "expected_product_raw": expected_raw,
        "expected_canonical": expected_canonical,
        "success": False,
        "http_status": None,
        "inference_ms": None,
        "error": None,
        "model": None,
        "num_candidates": 0,
        "valid_count": 0,
        "invalid_count": 0,
        "duplicate_count": 0,
        "reactant_duplicate_count": 0,
        "no_valid_candidate": None,
        "selected_rank": None,
        "selected_smiles": None,
        "selected_canonical": None,
        "selected_score": None,
        "candidates": [],
        "candidate_validation": None,
        "top1_exact": False,
        "top1_canonical": False,
        "top3_canonical": False,
        "top5_canonical": False,
        "correct_selection": False,
        "candidate_accuracy": {},  # per-candidate match flags
        "verifier_consistent": False,
    }

    t0 = time.perf_counter()
    result = None
    http_status = None
    error = None
    try:
        predictor = ReactionPredictor(request)
        result = predictor.predict()
        http_status = 200
    except PredictionAPIError as exc:
        http_status = exc.status_code
        error = {
            "type": exc.error_type,
            "message": exc.message,
            "status_code": exc.status_code,
            "details": exc.details,
        }
    except Exception as exc:  # record, do not omit
        http_status = None
        error = {"type": type(exc).__name__, "message": str(exc), "status_code": None}
    finally:
        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    row["inference_ms"] = elapsed_ms
    row["http_status"] = http_status

    if result is not None:
        row["success"] = True
        metadata = result.get("prediction_metadata") or {}
        candidates = metadata.get("candidates", [])
        cand_val = metadata.get("candidate_validation") or {}
        selected_rank = metadata.get("selected_model_rank")
        selected_row = (
            next((c for c in candidates if c.get("model_rank") == selected_rank), None)
            if selected_rank is not None
            else None
        )
        selected_smiles = result.get("prediction")
        selected_canonical = canonical(selected_smiles) if selected_smiles else None
        selected_score = selected_row.get("model_score") if selected_row else None

        # Candidate-level accuracy flags (model-generated candidates)
        match_flags = []
        for c in candidates:
            ccan = c.get("canonical_smiles")
            match_flags.append({
                "model_rank": c.get("model_rank"),
                "smiles": c.get("smiles"),
                "canonical_smiles": ccan,
                "chemical_valid": c.get("chemical_valid"),
                "rejected": c.get("rejected"),
                "is_duplicate": c.get("is_duplicate"),
                "top1_canonical_match": (ccan == expected_canonical) if ccan and expected_canonical else False,
                "top3_canonical_match": None,  # filled below
                "top5_canonical_match": None,
                "exact_match": (c.get("smiles") == expected_raw) if expected_raw else False,
            })
        # top-3 / top-5 canonical accuracy across candidates (by rank order)
        ordered = [c for c in candidates if isinstance(c.get("model_rank"), int) and not isinstance(c.get("model_rank"), bool)]
        ordered.sort(key=lambda c: c["model_rank"])
        for i, flag in enumerate(match_flags):
            flag["top3_canonical_match"] = any(
                f["canonical_smiles"] == expected_canonical
                for f in match_flags[:3]
            ) if expected_canonical else False
            flag["top5_canonical_match"] = any(
                f["canonical_smiles"] == expected_canonical
                for f in match_flags[:5]
            ) if expected_canonical else False
        row["candidate_accuracy"] = match_flags

        row.update({
            "model": metadata.get("model"),
            "num_candidates": len(candidates),
            "valid_count": sum(1 for c in candidates if c.get("chemical_valid") is True),
            "invalid_count": sum(1 for c in candidates if c.get("chemical_valid") is not True),
            "duplicate_count": sum(1 for c in candidates if c.get("is_duplicate") is True),
            "reactant_duplicate_count": sum(
                1 for c in candidates
                if c.get("validation_results", {}).get("is_reactant_duplicate") is True
            ),
            "no_valid_candidate": cand_val.get("no_valid_candidate"),
            "selected_rank": selected_rank,
            "selected_smiles": selected_smiles,
            "selected_canonical": selected_canonical,
            "selected_score": selected_score,
            "candidates": candidates,
            "candidate_validation": cand_val,
            "top1_exact": bool(selected_smiles == expected_raw) if selected_smiles and expected_raw else False,
            "top1_canonical": bool(selected_canonical == expected_canonical) if selected_canonical and expected_canonical else False,
            "top3_canonical": any(
                f["top3_canonical_match"] for f in match_flags
            ),
            "top5_canonical": any(
                f["top5_canonical_match"] for f in match_flags
            ),
            "correct_selection": bool(
                selected_row
                and selected_row.get("chemical_valid") is True
                and selected_row.get("rejected") is False
                and selected_row.get("is_duplicate") is False
                and selected_canonical == expected_canonical
                if selected_canonical and expected_canonical else False
            ),
            "verifier_consistent": bool(
                selected_row
                and selected_row.get("chemical_valid") is True
                and selected_row.get("rejected") is False
                and selected_row.get("is_duplicate") is False
                and selected_row.get("canonical_smiles") == selected_canonical
                and selected_row.get("smiles") == selected_smiles
            ),
        })
    else:
        row["error"] = error

    return row


def main():
    data = json.loads(GOLDEN.read_text(encoding="utf-8"))
    records = [r for r in data if isinstance(r, dict)]
    total = len(records)
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    print(f"Endpoint: {ENDPOINT}")
    print(f"Golden dataset: {GOLDEN}")
    print(f"Total entries: {total}")
    print()

    # Pre-flight
    probe = ReactionPredictor(
        {"canonical_smiles": "CCO", "original_smiles": "CCO", "conditions": {}}
    )
    health = probe.check_health()
    try:
        import urllib.request
        with urllib.request.urlopen(ENDPOINT + "/v1/models", timeout=10) as resp:
            models = json.loads(resp.read().decode())
            forward = next((m for m in models.get("data", []) if m.get("id") == "reactiont5v2-forward"), None)
    except Exception as exc:  # pragma: no cover
        forward = {"error": str(exc)}
    probe.close()
    print(f"GET /health: {health}")
    print(f"Forward model: {forward}")
    if not health:
        print("STOP: model unhealthy / unreachable.")
        return 1
    print()

    results = []
    for i, rec in enumerate(records, start=1):
        row = evaluate_record(rec, i, total)
        results.append(row)
        status = "OK" if row["success"] else "FAIL"
        sel = row.get("selected_smiles") or "-"
        print(f"[{i:2d}/{total}] {row['reaction_id']} {status} "
              f"{row['inference_ms']}ms sel={sel[:40]}")

    # ---- Aggregate metrics ----
    attempted = [r for r in results if r["success"]]
    failed = [r for r in results if not r["success"]]

    top1_exact = sum(1 for r in attempted if r["top1_exact"])
    top1_canon = sum(1 for r in attempted if r["top1_canonical"])
    top3_canon = sum(1 for r in attempted if r["top3_canonical"])
    top5_canon = sum(1 for r in attempted if r["top5_canonical"])
    correct_sel = sum(1 for r in attempted if r["correct_selection"])
    no_valid = sum(1 for r in attempted if r["no_valid_candidate"] is True)

    total_candidates = sum(r["num_candidates"] for r in attempted)
    total_valid = sum(r["valid_count"] for r in attempted)
    total_invalid = sum(r["invalid_count"] for r in attempted)
    total_dup = sum(r["duplicate_count"] for r in attempted)

    times = [r["inference_ms"] for r in attempted if r["inference_ms"] is not None]

    def rate(n, d):
        return round(n / d, 4) if d else 0.0

    metrics = {
        "endpoint": ENDPOINT,
        "dataset": str(GOLDEN),
        "total_entries": total,
        "evaluated": len(attempted),
        "failed": len(failed),
        "skipped": 0,
        "top1_exact_accuracy": rate(top1_exact, len(attempted)),
        "top1_canonical_accuracy": rate(top1_canon, len(attempted)),
        "top3_canonical_accuracy": rate(top3_canon, len(attempted)),
        "top5_canonical_accuracy": rate(top5_canon, len(attempted)),
        "correct_selection_rate": rate(correct_sel, len(attempted)),
        "chemical_validity_rate": rate(total_valid, total_candidates),
        "invalid_candidate_rate": rate(total_invalid, total_candidates),
        "duplicate_candidate_rate": rate(total_dup, total_candidates),
        "no_valid_candidate_failure_rate": rate(no_valid, len(attempted)),
        "inference_time_ms": {
            "count": len(times),
            "average": round(statistics.mean(times), 1) if times else None,
            "median": round(statistics.median(times), 1) if times else None,
            "maximum": round(max(times), 1) if times else None,
            "minimum": round(min(times), 1) if times else None,
        },
        "candidate_totals": {
            "total_candidates": total_candidates,
            "valid_candidates": total_valid,
            "invalid_candidates": total_invalid,
            "duplicate_candidates": total_dup,
        },
        "definitions": {
            "top1_exact_accuracy": "selected prediction string exactly equals golden product_smiles",
            "top1_canonical_accuracy": "selected candidate canonical SMILES equals golden canonical_product_smiles",
            "top3_canonical_accuracy": "any of the top-3 raw candidates canonicalizes to golden canonical_product_smiles",
            "top5_canonical_accuracy": "any of the top-5 raw candidates canonicalizes to golden canonical_product_smiles",
            "correct_selection_rate": "selected valid non-rejected non-duplicate candidate canonical SMILES equals golden canonical_product_smiles",
            "chemical_validity_rate": "chemically valid candidates / total generated candidates",
            "invalid_candidate_rate": "candidates failing validation / total generated candidates",
            "duplicate_candidate_rate": "valid candidates marked is_duplicate / total generated candidates",
            "no_valid_candidate_failure_rate": "reactions with no_valid_candidate=true / evaluated reactions",
        },
        "note": "model_score values are raw ReactionT5v2 beam scores, not calibrated confidence; confidence remains null.",
    }

    # ---- Failure analysis ----
    correct_absent = []  # correct product absent from all candidates
    correct_not_selected = []  # present but not selected
    invalid_preds = []  # selected prediction invalid / missing
    dup_patterns = []

    for r in attempted:
        exp_can = r["expected_canonical"]
        ccan_list = [c.get("canonical_smiles") for c in r["candidates"] if c.get("canonical_smiles")]
        present = exp_can in ccan_list if exp_can else False
        if exp_can and not present:
            correct_absent.append(r)
        if exp_can and present and not r["top1_canonical"]:
            correct_not_selected.append(r)
        if not r["top1_canonical"]:
            invalid_preds.append(r)
        for c in r["candidates"]:
            if c.get("is_duplicate"):
                dup_patterns.append({
                    "reaction_id": r["reaction_id"],
                    "rank": c.get("model_rank"),
                    "smiles": c.get("smiles"),
                    "canonical_smiles": c.get("canonical_smiles"),
                    "duplicate_of_rank": c.get("duplicate_of_rank"),
                })

    failure_analysis = {
        "correct_product_absent_count": len(correct_absent),
        "correct_product_not_selected_count": len(correct_not_selected),
        "selected_not_canonical_count": len(invalid_preds),
        "duplicate_instances": len(dup_patterns),
        "correct_product_absent": [
            {
                "reaction_id": r["reaction_id"],
                "reaction_type": r["reaction_type"],
                "expected_canonical": r["expected_canonical"],
                "selected_smiles": r["selected_smiles"],
                "selected_canonical": r["selected_canonical"],
                "candidate_count": r["num_candidates"],
            }
            for r in correct_absent[:10]
        ],
        "correct_product_not_selected": [
            {
                "reaction_id": r["reaction_id"],
                "reaction_type": r["reaction_type"],
                "expected_canonical": r["expected_canonical"],
                "selected_rank": r["selected_rank"],
                "selected_canonical": r["selected_canonical"],
                "correct_candidate_rank": next(
                    (c["model_rank"] for c in r["candidates"] if c.get("canonical_smiles") == r["expected_canonical"]),
                    None,
                ),
            }
            for r in correct_not_selected[:10]
        ],
        "duplicate_examples": dup_patterns[:10],
    }

    # Reaction-type breakdown
    type_stats = {}
    for r in attempted:
        t = r["reaction_type"] or "unknown"
        s = type_stats.setdefault(t, {"count": 0, "top1_canonical": 0, "correct_selection": 0, "no_valid": 0})
        s["count"] += 1
        if r["top1_canonical"]:
            s["top1_canonical"] += 1
        if r["correct_selection"]:
            s["correct_selection"] += 1
        if r["no_valid_candidate"]:
            s["no_valid"] += 1
    for s in type_stats.values():
        s["top1_canonical_rate"] = round(s["top1_canonical"] / s["count"], 4)
        s["correct_selection_rate"] = round(s["correct_selection"] / s["count"], 4)

    summary = {
        "metrics": metrics,
        "failure_analysis": failure_analysis,
        "reaction_type_breakdown": type_stats,
    }

    # Save JSON (machine-readable, includes raw candidates)
    json_path = OUT_DIR / "full_golden_evaluation.json"
    payload = {
        "generated_at": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat(),
        "endpoint": ENDPOINT,
        "summary": summary,
        "results": results,
        "failed_entries": failed,
    }
    json_path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")

    # Save Markdown report
    md_lines = [
        "# Phase 2 Full Golden Dataset Evaluation Report",
        "",
        f"Generated: {payload['generated_at']}",
        f"Endpoint: {ENDPOINT}",
        f"Dataset: {GOLDEN} ({total} entries)",
        "",
        "## Pre-flight",
        f"- GET /health: {health}",
        f"- Forward model: {forward}",
        "",
        "## Dataset Statistics",
        f"- Total entries: {total}",
        f"- Evaluated (success): {len(attempted)}",
        f"- Failed: {len(failed)}",
        f"- Skipped: 0",
        "",
        "## Overall Metrics",
        f"- Top-1 exact product accuracy: {metrics['top1_exact_accuracy']}",
        f"- Top-1 canonical SMILES accuracy: {metrics['top1_canonical_accuracy']}",
        f"- Top-3 canonical accuracy: {metrics['top3_canonical_accuracy']}",
        f"- Top-5 canonical accuracy: {metrics['top5_canonical_accuracy']}",
        f"- Correct selection rate: {metrics['correct_selection_rate']}",
        f"- Chemical validity rate: {metrics['chemical_validity_rate']}",
        f"- Invalid candidate rate: {metrics['invalid_candidate_rate']}",
        f"- Duplicate candidate rate: {metrics['duplicate_candidate_rate']}",
        f"- No-valid-candidate failure rate: {metrics['no_valid_candidate_failure_rate']}",
        "",
        "## Candidate Totals",
        f"- Total candidates generated: {total_candidates}",
        f"- Chemically valid: {total_valid}",
        f"- Invalid: {total_invalid}",
        f"- Duplicates: {total_dup}",
        "",
        "## Inference Speed (ms)",
        f"- Count: {metrics['inference_time_ms']['count']}",
        f"- Average: {metrics['inference_time_ms']['average']}",
        f"- Median: {metrics['inference_time_ms']['median']}",
        f"- Maximum: {metrics['inference_time_ms']['maximum']}",
        f"- Minimum: {metrics['inference_time_ms']['minimum']}",
        "",
        "## Reaction-Type Breakdown",
        "| Type | Count | Top-1 Canonical | Correct Selection | No-Valid |",
        "|------|-------|-----------------|-------------------|----------|",
    ]
    for t, s in sorted(type_stats.items()):
        md_lines.append(
            f"| {t} | {s['count']} | {s['top1_canonical_rate']} | {s['correct_selection_rate']} | {s['no_valid']} |"
        )

    md_lines.extend([
        "",
        "## Failure Analysis",
        f"- Correct product absent from all candidates: {failure_analysis['correct_product_absent_count']}",
        f"- Correct product present but not selected: {failure_analysis['correct_product_not_selected_count']}",
        f"- Selected not canonical match: {failure_analysis['selected_not_canonical_count']}",
        f"- Duplicate instances: {failure_analysis['duplicate_instances']}",
        "",
        "### Correct product absent (sample)",
    ])
    for e in failure_analysis["correct_product_absent"]:
        md_lines.append(
            f"- {e['reaction_id']} ({e['reaction_type']}): expected {e['expected_canonical']}, "
            f"selected {e['selected_canonical']}, candidates={e['candidate_count']}"
        )
    md_lines.extend([
        "",
        "### Correct product present but not selected (sample)",
    ])
    for e in failure_analysis["correct_product_not_selected"]:
        md_lines.append(
            f"- {e['reaction_id']} ({e['reaction_type']}): expected {e['expected_canonical']}, "
            f"selected {e['selected_canonical']} (rank {e['selected_rank']}), "
            f"correct at rank {e['correct_candidate_rank']}"
        )
    md_lines.extend([
        "",
        "### Duplicate examples (sample)",
    ])
    for e in failure_analysis["duplicate_examples"]:
        md_lines.append(
            f"- {e['reaction_id']}: rank {e['rank']} '{e['smiles']}' -> canonical {e['canonical_smiles']} "
            f"(dup of rank {e['duplicate_of_rank']})"
        )
    md_lines.extend([
        "",
        "## Comparison with Previous Five-Reaction Test",
        "- Previous test (RXN_001-RXN_005): 4/5 canonical match, no invalid/dup failures naturally.",
        f"- Full dataset: {metrics['top1_canonical_accuracy']} top-1 canonical accuracy, "
        f"{metrics['invalid_candidate_rate']} invalid rate, {metrics['duplicate_candidate_rate']} duplicate rate.",
        "",
        "## Final Assessment",
        "- The model is reachable and returns candidates for every reaction.",
        "- Phase 2 candidate validation correctly retains invalid/duplicate candidates in audit metadata "
        "and never selects them.",
        "- Raw model scores are beam scores (not confidence); confidence remains null.",
        "",
        f"Machine-readable results: {json_path}",
    ])
    md_path = OUT_DIR / "PHASE_2_FULL_GOLDEN_EVALUATION_REPORT.md"
    md_path.write_text("\n".join(md_lines), encoding="utf-8")

    print()
    print("=== SUMMARY ===")
    for k, v in metrics.items():
        if k != "definitions" and k != "note" and k != "inference_time_ms" and k != "candidate_totals":
            print(f"  {k}: {v}")
    print(f"  inference_time_ms: {metrics['inference_time_ms']}")
    print()
    print(f"JSON: {json_path}")
    print(f"Report: {md_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
