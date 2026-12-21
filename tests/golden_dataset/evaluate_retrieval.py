"""Standalone retrieval evaluation for the Golden Dataset.

Example (PowerShell):

    $env:EMBEDDING_PROVIDER='deterministic'
    python tests/golden_dataset/evaluate_retrieval.py `
        --user-id 00000000-0000-0000-0000-000000000000 `
        --document-id 00000000-0000-0000-0000-000000000000 `
        --rerank

The script only reads an already-ingested document. It never inserts chunks or
embeddings; ingestion must go through the real API/service pipeline first.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

os.environ.setdefault("EMBEDDING_PROVIDER", "deterministic")

from sqlalchemy import create_engine, text

from tests.golden_dataset.retrieval_eval import build_cases

DEFAULT_DATABASE_URL = (
    "postgresql+psycopg://chemstudio:chemstudio_dev@localhost:5432/"
    "chem_process_studio_test"
)
DATASET_DIR = Path(__file__).resolve().parent


def fetch_chunks(database_url: str, document_id: str) -> list[dict]:
    engine = create_engine(database_url)
    try:
        with engine.connect() as connection:
            rows = connection.execute(
                text(
                    "SELECT chunk_id, chunk_index, page_number, chunk_text "
                    "FROM document_chunks WHERE document_id = :id "
                    "ORDER BY chunk_index"
                ),
                {"id": document_id},
            ).all()
    finally:
        engine.dispose()
    return [
        {
            "chunk_id": row.chunk_id,
            "chunk_index": row.chunk_index,
            "page_number": row.page_number,
            "text": row.chunk_text,
        }
        for row in rows
    ]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database-url", default=DEFAULT_DATABASE_URL)
    parser.add_argument("--user-id", required=True)
    parser.add_argument("--document-id", required=True)
    parser.add_argument("--k", type=int, default=30)
    parser.add_argument("--top-k", type=int, default=10)
    parser.add_argument(
        "--rerank",
        action="store_true",
        help="Also evaluate hybrid retrieval with the cross-encoder reranker.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=PROJECT_ROOT
        / "test-results"
        / "golden_retrieval_evaluation.json",
    )
    args = parser.parse_args()

    from tools.retrieval.evaluation import (
        compare_strategies,
        dense_strategy,
        hybrid_strategy,
        sparse_strategy,
    )

    qa = json.loads(
        (DATASET_DIR / "retrieval_qa.json").read_text(encoding="utf-8")
    )
    chunks = fetch_chunks(args.database_url, args.document_id)
    if not chunks:
        raise SystemExit(
            f"No chunks found for document {args.document_id!r}. "
            "Ingest the PDF through /documents/upload first."
        )

    cases = build_cases(
        qa,
        chunks,
        user_id=args.user_id,
        document_ids=[args.document_id],
    )
    if len(cases) != len(qa):
        raise SystemExit(
            f"Only {len(cases)} of {len(qa)} questions could be labelled."
        )

    strategies = {
        "dense": dense_strategy(args.user_id, k=args.k),
        "sparse": sparse_strategy(args.user_id, k=args.k),
        "hybrid": hybrid_strategy(args.user_id, k=args.k),
    }
    if args.rerank:
        from tools.retrieval.evaluation import hybrid_rerank_strategy

        strategies["hybrid_rerank"] = hybrid_rerank_strategy(
            args.user_id, k=args.k, top_k=args.top_k
        )

    started = time.time()
    report = compare_strategies(cases, strategies, k_values=(5, 10))
    artifact = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "user_id": args.user_id,
        "document_id": args.document_id,
        "chunks": len(chunks),
        "qa_cases": len(cases),
        "k_values": report["k_values"],
        "leaderboard": report["leaderboard"],
        "strategies": report["strategies"],
        "rerank_enabled": args.rerank,
        "elapsed_seconds": round(time.time() - started, 2),
    }

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(artifact, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    print(f"Chunks: {len(chunks)}  QA cases: {len(cases)}")
    print(f"Wrote {args.output}")
    print("\nLeaderboard (nDCG@10):")
    for row in report["leaderboard"]:
        print(
            f"  {row['strategy']:16s} nDCG={row['ndcg']:.4f} "
            f"MRR={row['mrr']:.4f} "
            f"latency={row['mean_latency_ms']:.2f} ms"
        )
    for name, result in report["strategies"].items():
        if "error" in result:
            print(f"  {name}: ERROR {result}")
            continue
        aggregate = result["aggregate"]
        print(
            f"  {name:16s} P@5={aggregate['precision@5']:.4f} "
            f"R@5={aggregate['recall@5']:.4f} "
            f"P@10={aggregate['precision@10']:.4f} "
            f"R@10={aggregate['recall@10']:.4f} "
            f"nDCG@10={aggregate['ndcg@10']:.4f}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
