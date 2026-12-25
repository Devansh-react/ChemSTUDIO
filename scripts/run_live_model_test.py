"""Small live ReactionT5v2 integration test (Phase 2).

Runs 5 representative reactions from the golden dataset against the local
ReactionT5v2 service at http://127.0.0.1:8000 using the existing Phase 2
ReactionPredictor / adapter / candidate-validator path.

No mocked model responses; no model modification; no new ranking logic; raw
model scores are kept separate from confidence.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.prediction.Rxn_predict_tool import ReactionPredictor, PredictionAPIError  # noqa: E402
from tools.prediction.candidate_validator import validate_candidates  # noqa: E402
from tools.chemistry.RDKit_tool import validate_smiles  # noqa: E402
from rdkit import Chem  # noqa: E402

GOLDEN = ROOT / "tests" / "golden_dataset" / "reactions.json"
ENDPOINT = "http://127.0.0.1:8000"
N = 5


def canonical(smiles):
    """RDKit canonical isomeric SMILES or None."""
    if not isinstance(smiles, str) or not smiles.strip():
        return None
    mol = Chem.MolFromSmiles(smiles)
    if mol is None:
        return None
    return Chem.MolToSmiles(mol, isomericSmiles=True)


def build_conditions(record):
    """Mirror build_golden_request / golden_conditions from the eval harness."""
    conditions = dict(record.get("conditions") or {})
    for key in ("reagents", "catalysts", "solvents"):
        val = record.get(key)
        if isinstance(val, list) and val:
            conditions[key] = list(val)
    return conditions


def main():
    # Set the endpoint only when the script is actually run, not at import
    # time: pytest collects this *_test.py file and an import-time default
    # would leak into unrelated tests.
    os.environ.setdefault("REACTION_T5V2_ENDPOINT", ENDPOINT)

    records = [
        r for r in json.loads(GOLDEN.read_text(encoding="utf-8")) if isinstance(r, dict)
    ][:N]

    # ---- Pre-flight ------------------------------------------------------
    probe = ReactionPredictor(
        {"canonical_smiles": "CCO", "original_smiles": "CCO", "conditions": {}}
    )
    health = probe.check_health()
    probes = probe.adapter.probe_service_endpoints()
    model_name = None
    try:
        import urllib.request
        with urllib.request.urlopen(ENDPOINT + "/v1/models", timeout=10) as resp:
            models = json.loads(resp.read().decode())
            for m in models.get("data", []):
                if m.get("id") == "reactiont5v2-forward":
                    model_name = m.get("id")
    except Exception as exc:  # pragma: no cover - diagnostics only
        model_name = f"unavailable ({exc})"
    probe.close()

    print("=== PRE-FLIGHT ===")
    print(f"Endpoint: {ENDPOINT}")
    print(f"GET /health: {health}")
    print(f"GET /v1/models forward model: {model_name}")
    print(f"Probe endpoints: {probes}")
    print()

    live_results = []
    for rec in records:
        reactants = ".".join(
            rec.get("canonical_reactant_smiles") or rec.get("reactant_smiles") or []
        )
        conditions = build_conditions(rec)
        expected_raw = rec.get("product_smiles")
        expected = rec.get("canonical_product_smiles")

        request = {
            "canonical_smiles": reactants,
            "original_smiles": reactants,
            "conditions": conditions,
            "mechanism": None,
        }

        t0 = time.perf_counter()
        http_status = None
        error = None
        result = None
        try:
            predictor = ReactionPredictor(request)
            result = predictor.predict()
            http_status = 200  # raise_for_status guarantees 2xx on success
        except PredictionAPIError as exc:
            http_status = exc.status_code
            error = {
                "type": exc.error_type,
                "message": exc.message,
                "status_code": exc.status_code,
                "details": exc.details,
            }
        except Exception as exc:  # pragma: no cover - diagnostics only
            error = {"type": type(exc).__name__, "message": str(exc), "status_code": None}
        finally:
            elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)

        row = {
            "reaction_id": rec.get("reaction_id"),
            "reaction_type": rec.get("reaction_type"),
            "reactants": reactants,
            "reagent": "; ".join(rec.get("reagents", [])),
            "expected_product": expected_raw,
            "expected_canonical": expected,
            "success": result is not None,
            "http_status": http_status,
            "inference_ms": elapsed_ms,
            "error": error,
        }

        if result is not None:
            metadata = result.get("prediction_metadata") or {}
            candidates = metadata.get("candidates", [])
            cand_val = metadata.get("candidate_validation") or {}
            selected_rank = metadata.get("selected_model_rank")
            selected_row = (
                next((c for c in candidates if c.get("model_rank") == selected_rank), None)
                if selected_rank
                else None
            )
            selected_smiles = result.get("prediction")
            selected_canonical = canonical(selected_smiles) if selected_smiles else None

            # Verifier-consistency check: selected candidate must be valid,
            # non-rejected, non-duplicate, and its canonical SMILES must match
            # both the candidate row and the prediction.
            verifier_ok = bool(
                selected_row
                and selected_row.get("chemical_valid") is True
                and selected_row.get("rejected") is False
                and selected_row.get("is_duplicate") is False
                and selected_row.get("canonical_smiles") == selected_canonical
                and selected_row.get("smiles") == selected_smiles
            )

            row.update({
                "model": metadata.get("model"),
                "model_version": metadata.get("version"),
                "num_candidates": len(candidates),
                "candidates": candidates,
                "candidate_validation": cand_val,
                "no_valid_candidate": cand_val.get("no_valid_candidate"),
                "selected_rank": selected_rank,
                "selected_smiles": selected_smiles,
                "selected_canonical": selected_canonical,
                "selected_row": selected_row,
                "valid_count": sum(1 for c in candidates if c.get("chemical_valid")),
                "invalid_count": sum(1 for c in candidates if not c.get("chemical_valid")),
                "duplicate_count": sum(1 for c in candidates if c.get("is_duplicate")),
                "reactant_duplicate_count": sum(
                    1
                    for c in candidates
                    if c.get("validation_results", {}).get("is_reactant_duplicate") is True
                ),
                "all_invalid_retained": all(
                    c.get("rejected") is True for c in candidates
                    if not c.get("chemical_valid")
                ),
                "invalid_not_selectable": not any(
                    c.get("chemical_valid") is False
                    and c.get("model_rank") == selected_rank
                    for c in candidates
                ),
                "verifier_consistent": verifier_ok,
                "exact_match": bool(selected_smiles == expected_raw) if selected_smiles and expected_raw else False,
                "canonical_match": bool(selected_canonical == expected) if selected_canonical and expected else False,
            })
        live_results.append(row)

    print("=== LIVE RESULTS (%d reactions) ===" % N)
    for row in live_results:
        print(json.dumps(row, indent=2, default=str))
        print("-" * 60)

    return {
        "endpoint": ENDPOINT,
        "model": model_name,
        "health": health,
        "probes": probes,
        "results": live_results,
    }


if __name__ == "__main__":
    main()
