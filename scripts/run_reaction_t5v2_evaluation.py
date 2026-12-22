r"""Run live ReactionT5v2 checks and golden-dataset evaluation.

The model endpoint must be provided by the operator, either with --endpoint
or the REACTION_T5V2_ENDPOINT environment variable:

    py -3.11 scripts\run_reaction_t5v2_evaluation.py ^
        --endpoint http://<MODEL_HOST>:8000 --mode all

Artifacts are written to test-results/reaction_t5v2_evaluation/ by default:
raw HTTP responses, validation/deduplication/selection metadata, golden
metrics, and a JSON/Markdown summary. If no endpoint is supplied, the script
records a blocked summary and exits with code 2 without making network calls.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.prediction.evaluation import (  # noqa: E402
    DEFAULT_GOLDEN_DATASET,
    DEFAULT_OUTPUT_DIR,
    run_evaluation,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Evaluate a user-provided ReactionT5v2 service and optionally "
            "the ChemStudio golden reaction dataset."
        )
    )
    parser.add_argument(
        "--endpoint",
        default=os.getenv("REACTION_T5V2_ENDPOINT"),
        help=(
            "ReactionT5v2 base URL, for example http://<MODEL_HOST>:8000. "
            "Defaults to REACTION_T5V2_ENDPOINT."
        ),
    )
    parser.add_argument(
        "--mode",
        choices=("all", "live", "golden"),
        default="all",
        help="Run live checks, golden evaluation, or both (default: all).",
    )
    parser.add_argument(
        "--output-dir",
        default=str(DEFAULT_OUTPUT_DIR),
        help="Directory for raw responses, validation results, and reports.",
    )
    parser.add_argument(
        "--dataset",
        default=str(DEFAULT_GOLDEN_DATASET),
        help="Path to the golden reactions JSON dataset.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=120.0,
        help="HTTP request timeout in seconds (default: 120).",
    )
    parser.add_argument(
        "--num-beams",
        type=int,
        default=5,
        help="ReactionT5v2 num_beams request value (default: 5).",
    )
    parser.add_argument(
        "--num-return-sequences",
        type=int,
        default=5,
        help="ReactionT5v2 num_return_sequences request value (default: 5).",
    )
    parser.add_argument(
        "--top-k",
        type=int,
        default=5,
        help="Top-k value for model accuracy reporting (default: 5).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        summary = run_evaluation(
            endpoint=args.endpoint,
            mode=args.mode,
            output_dir=args.output_dir,
            timeout=args.timeout,
            num_beams=args.num_beams,
            num_return_sequences=args.num_return_sequences,
            top_k=args.top_k,
            dataset_path=args.dataset,
        )
    except Exception as error:  # pragma: no cover - CLI boundary
        print(
            f"ReactionT5v2 evaluation failed: {type(error).__name__}: {error}",
            file=sys.stderr,
        )
        return 1

    status = summary.get("status")
    print(f"Status: {status}")
    if summary.get("endpoint"):
        print(f"Endpoint: {summary['endpoint']}")
    if summary.get("blocked_reason"):
        print(summary["blocked_reason"])
        print(f"Summary: {Path(args.output_dir) / 'run_summary.json'}")
        return 2
    live = summary.get("live_checks")
    if isinstance(live, dict):
        passed = sum(1 for check in live.get("checks", []) if check.get("passed"))
        total = len(live.get("checks", []))
        print(f"Live checks: {passed}/{total} passed")
    golden = summary.get("golden_evaluation")
    if isinstance(golden, dict) and "metrics" in golden:
        metrics = golden["metrics"]
        print(f"Golden records: {metrics.get('total_records')}")
        print(
            "Golden exact/canonical match rates: "
            f"{metrics.get('exact_product_match_rate')} / "
            f"{metrics.get('canonical_smiles_match_rate')}"
        )
        print(
            "Golden top-1/top-3/top-5/top-k accuracy: "
            f"{metrics.get('top_1_accuracy')} / "
            f"{metrics.get('top_3_accuracy')} / "
            f"{metrics.get('top_5_accuracy')} / "
            f"{metrics.get('top_k_accuracy')}"
        )
        print(
            "Chemical validity / invalid / duplicate rates: "
            f"{metrics.get('chemical_validity_rate')} / "
            f"{metrics.get('invalid_candidate_rate')} / "
            f"{metrics.get('duplicate_candidate_rate')}"
        )
        print(
            "Correct selection rate: "
            f"{metrics.get('correct_selection_rate')}"
        )
    elif isinstance(golden, dict):
        print(
            f"Golden evaluation: {golden.get('status')} "
            f"({golden.get('reason', '-')})"
        )
    print(f"Output directory: {args.output_dir}")
    if status == "completed_with_failures":
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
