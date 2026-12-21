"""Reproducible retrieval evaluation on an existing user-scoped index.

Example fixture:

    {
      "user_id": "00000000-0000-0000-0000-000000000000",
      "document_ids": ["..."],
      "cases": [
        {
          "case_id": "sn2-1",
          "query": "SN2 reaction in polar aprotic solvent",
          "relevant_chunk_ids": ["chunk-a", "chunk-b"]
        }
      ]
    }

Run every strategy and write a JSON report:

    python scripts/run_retrieval_evaluation.py \
        --fixture evaluation_cases.json \
        --strategy dense sparse hybrid hybrid_rerank \
        --k 5 10 \
        --output retrieval_report.json

The fixture contains only chunk IDs produced by this deployment; no PDF is
re-ingested and no embedding is regenerated.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from tools.retrieval.evaluation import (  # noqa: E402
    compare_strategies,
    dense_strategy,
    hybrid_rerank_strategy,
    hybrid_strategy,
    sparse_strategy,
)


STRATEGY_FACTORIES = {
    "dense": dense_strategy,
    "sparse": sparse_strategy,
    "hybrid": hybrid_strategy,
    "hybrid_rerank": hybrid_rerank_strategy,
}


def _load_fixture(path: Path) -> tuple[list[dict], str | None, list[str] | None]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(payload, list):
        cases = payload
        return cases, None, None
    if not isinstance(payload, dict) or not isinstance(payload.get("cases"), list):
        raise ValueError("Fixture must be a list of cases or an object with 'cases'.")
    return (
        payload["cases"],
        payload.get("user_id"),
        payload.get("document_ids"),
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture", required=True, type=Path)
    parser.add_argument(
        "--strategy",
        nargs="+",
        default=["hybrid"],
        choices=sorted(STRATEGY_FACTORIES),
    )
    parser.add_argument("--k", nargs="+", type=int, default=[5, 10])
    parser.add_argument("--user-id", default=None)
    parser.add_argument("--document-id", action="append", default=None)
    parser.add_argument("--candidate-k", type=int, default=30)
    parser.add_argument("--output", type=Path, default=None)
    args = parser.parse_args()

    cases, fixture_user, fixture_documents = _load_fixture(args.fixture)
    user_id = args.user_id or fixture_user
    documents = args.document_id or fixture_documents
    if documents:
        for case in cases:
            case.setdefault("document_ids", documents)

    strategies = {
        name: STRATEGY_FACTORIES[name](
            user_id,
            k=args.candidate_k,
        )
        for name in args.strategy
    }
    report = compare_strategies(cases, strategies, k_values=args.k)
    report["fixture"] = str(args.fixture)
    report["user_id"] = user_id
    rendered = json.dumps(report, indent=2, default=str)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered, encoding="utf-8")
        print(f"Wrote {args.output}")
    else:
        print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
