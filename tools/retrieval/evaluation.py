"""Offline evaluation helpers for the RAG v2 retrieval pipeline.

The metric functions are pure and dependency-free so they can be unit-tested
without a database or an embedding model. ``evaluate_cases`` and
``compare_strategies`` add reproducible measurement around any retriever
callable, including per-query latency.
"""

from __future__ import annotations

import math
import re
import statistics
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any


def _unique(values: Iterable[str]) -> list[str]:
    """De-duplicate retrieved IDs while preserving rank order."""
    seen: set[str] = set()
    ordered: list[str] = []
    for value in values:
        key = str(value)
        if key in seen:
            continue
        seen.add(key)
        ordered.append(key)
    return ordered


def _relevance_map(
    relevant_chunk_ids: Iterable[str] | Mapping[str, float],
) -> dict[str, float]:
    if isinstance(relevant_chunk_ids, Mapping):
        return {
            str(key): float(value)
            for key, value in relevant_chunk_ids.items()
            if float(value) > 0
        }
    return {str(key): 1.0 for key in relevant_chunk_ids}


def context_relevance(
    retrieved_chunk_ids: Iterable[str],
    relevant_chunk_ids: Iterable[str],
) -> float:
    """Relevant retrieved chunks divided by all retrieved chunks."""
    retrieved = list(retrieved_chunk_ids)
    relevant = set(relevant_chunk_ids)

    if not retrieved:
        return 0.0

    return sum(
        chunk_id in relevant
        for chunk_id in retrieved
    ) / len(retrieved)


def recall_at_k(
    retrieved_chunk_ids: Iterable[str],
    relevant_chunk_ids: Iterable[str],
    k: int,
) -> float:
    """Relevant chunks found in the first k results divided by all relevant chunks."""
    if k <= 0:
        return 0.0

    relevant = set(relevant_chunk_ids)
    if not relevant:
        return 0.0

    retrieved_at_k = set(list(retrieved_chunk_ids)[:k])
    return len(retrieved_at_k & relevant) / len(relevant)


def reciprocal_rank(
    retrieved_chunk_ids: Iterable[str],
    relevant_chunk_ids: Iterable[str],
) -> float:
    """Return the reciprocal rank of the first relevant retrieved chunk."""
    relevant = set(relevant_chunk_ids)

    for rank, chunk_id in enumerate(retrieved_chunk_ids, start=1):
        if chunk_id in relevant:
            return 1.0 / rank

    return 0.0


def precision_at_k(
    retrieved_chunk_ids: Iterable[str],
    relevant_chunk_ids: Iterable[str],
    k: int,
) -> float:
    """Relevant documents in the first k positions divided by k.

    The denominator is always ``k`` (not the number of returned results), which
    is the standard Precision@K definition and makes short result lists
    comparable across strategies. Duplicate IDs are counted once.
    """
    if k <= 0:
        return 0.0
    relevant = set(relevant_chunk_ids)
    retrieved = _unique(retrieved_chunk_ids)[:k]
    if not retrieved:
        return 0.0
    return sum(chunk_id in relevant for chunk_id in retrieved) / float(k)


def mean_reciprocal_rank(
    rankings: Iterable[
        tuple[Iterable[str], Iterable[str]]
    ],
) -> float:
    """Average reciprocal rank across queries.

    Empty rankings contribute zero rather than being dropped, so a retriever
    cannot improve its score by declining to answer hard queries.
    """
    scores = [
        reciprocal_rank(retrieved, relevant)
        for retrieved, relevant in rankings
    ]
    if not scores:
        return 0.0
    return sum(scores) / len(scores)


def _dcg_at_k(relevances: Sequence[float], k: int) -> float:
    total = 0.0
    for index, relevance in enumerate(relevances[:k], start=1):
        if relevance <= 0:
            continue
        total += (2.0**relevance - 1.0) / math.log2(index + 1.0)
    return total


def ndcg_at_k(
    retrieved_chunk_ids: Iterable[str],
    relevant_chunk_ids: Iterable[str] | Mapping[str, float],
    k: int,
) -> float:
    """Normalized discounted cumulative gain at k.

    Accepts binary relevant IDs or a mapping of ID to graded relevance. The
    ideal DCG is computed from the graded relevance labels, capped at k.
    """
    if k <= 0:
        return 0.0
    relevance = _relevance_map(relevant_chunk_ids)
    if not relevance:
        return 0.0

    retrieved = _unique(retrieved_chunk_ids)[:k]
    gains = [relevance.get(chunk_id, 0.0) for chunk_id in retrieved]
    dcg = _dcg_at_k(gains, k)

    ideal_gains = sorted(relevance.values(), reverse=True)[:k]
    ideal_dcg = _dcg_at_k(ideal_gains, k)
    if ideal_dcg <= 0:
        return 0.0
    return dcg / ideal_dcg


def _candidate_ids(results: Any) -> list[str]:
    """Accept chunk IDs, candidates, or a tuple with either."""
    if results is None:
        return []
    if isinstance(results, tuple):
        results = results[0]
    ids: list[str] = []
    for result in results:
        if isinstance(result, str):
            ids.append(result)
        elif isinstance(result, Mapping):
            chunk_id = result.get("chunk_id") or result.get("id")
            if chunk_id is not None:
                ids.append(str(chunk_id))
        else:
            chunk_id = getattr(result, "chunk_id", None)
            if chunk_id is not None:
                ids.append(str(chunk_id))
    return ids


def _percentile(values: Sequence[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    index = min(len(ordered) - 1, max(0, int(round(fraction * (len(ordered) - 1)))))
    return ordered[index]


def _latency_summary(latencies_ms: Sequence[float]) -> dict[str, float]:
    if not latencies_ms:
        return {
            "count": 0.0,
            "mean_ms": 0.0,
            "p50_ms": 0.0,
            "p95_ms": 0.0,
            "max_ms": 0.0,
        }
    return {
        "count": float(len(latencies_ms)),
        "mean_ms": statistics.fmean(latencies_ms),
        "p50_ms": _percentile(latencies_ms, 0.50),
        "p95_ms": _percentile(latencies_ms, 0.95),
        "max_ms": max(latencies_ms),
    }


def evaluate_cases(
    cases: Sequence[Mapping[str, Any]],
    retrieve: Callable[[Mapping[str, Any]], Any],
    *,
    k_values: Sequence[int] = (5, 10),
    strategy_name: str | None = None,
) -> dict[str, Any]:
    """Run a retriever over labelled cases and return aggregate metrics.

    Each case must provide ``query`` and ``relevant_chunk_ids``. The optional
    ``case_id`` is echoed in per-query details. ``retrieve`` receives the case
    mapping, which lets callers use per-case user/document authorization scope.
    """
    if not cases:
        raise ValueError("At least one evaluation case is required.")
    if not k_values or any(int(k) <= 0 for k in k_values):
        raise ValueError("k_values must contain positive integers.")

    ks = sorted({int(k) for k in k_values})
    per_case: list[dict[str, Any]] = []
    latencies: list[float] = []

    for index, case in enumerate(cases):
        if "relevant_chunk_ids" not in case:
            raise ValueError(
                f"Evaluation case {index} is missing relevant_chunk_ids."
            )
        started = time.perf_counter()
        results = retrieve(case)
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        latencies.append(elapsed_ms)

        retrieved = _candidate_ids(results)
        relevant = case["relevant_chunk_ids"]
        entry: dict[str, Any] = {
            "case_id": str(case.get("case_id", index)),
            "query": case.get("query"),
            "retrieved_chunk_ids": retrieved,
            "latency_ms": elapsed_ms,
            "reciprocal_rank": reciprocal_rank(retrieved, relevant),
        }
        for k in ks:
            entry[f"precision@{k}"] = precision_at_k(retrieved, relevant, k)
            entry[f"recall@{k}"] = recall_at_k(retrieved, relevant, k)
            entry[f"ndcg@{k}"] = ndcg_at_k(retrieved, relevant, k)
        per_case.append(entry)

    aggregate: dict[str, Any] = {
        "cases": len(per_case),
        "mrr": mean_reciprocal_rank(
            (entry["retrieved_chunk_ids"], case["relevant_chunk_ids"])
            for entry, case in zip(per_case, cases)
        ),
        "latency": _latency_summary(latencies),
    }
    for k in ks:
        aggregate[f"precision@{k}"] = statistics.fmean(
            entry[f"precision@{k}"] for entry in per_case
        )
        aggregate[f"recall@{k}"] = statistics.fmean(
            entry[f"recall@{k}"] for entry in per_case
        )
        aggregate[f"ndcg@{k}"] = statistics.fmean(
            entry[f"ndcg@{k}"] for entry in per_case
        )

    return {
        "strategy": strategy_name,
        "k_values": ks,
        "aggregate": aggregate,
        "per_case": per_case,
    }


def compare_strategies(
    cases: Sequence[Mapping[str, Any]],
    strategies: Mapping[str, Callable[[Mapping[str, Any]], Any]],
    *,
    k_values: Sequence[int] = (5, 10),
) -> dict[str, Any]:
    """Evaluate multiple retrievers on exactly the same labelled cases.

    The result includes a ``leaderboard`` ordered by nDCG at the largest k.
    Strategy exceptions are recorded per strategy and never silently scored as
    zero, so a broken retriever cannot look merely weak.
    """
    if not strategies:
        raise ValueError("At least one strategy is required.")
    if not k_values or any(int(k) <= 0 for k in k_values):
        raise ValueError("k_values must contain positive integers.")

    results: dict[str, Any] = {}
    primary_k = max(int(k) for k in k_values)
    for name, retrieve in strategies.items():
        try:
            results[name] = evaluate_cases(
                cases,
                retrieve,
                k_values=k_values,
                strategy_name=name,
            )
        except Exception as error:
            results[name] = {
                "strategy": name,
                "error": type(error).__name__,
                "detail": "Strategy evaluation failed.",
            }

    leaderboard = [
        {
            "strategy": name,
            "ndcg": result["aggregate"][f"ndcg@{primary_k}"],
            "mrr": result["aggregate"]["mrr"],
            "mean_latency_ms": result["aggregate"]["latency"]["mean_ms"],
        }
        for name, result in results.items()
        if "aggregate" in result
    ]
    leaderboard.sort(key=lambda row: row["ndcg"], reverse=True)

    return {
        "k_values": sorted({int(k) for k in k_values}),
        "leaderboard": leaderboard,
        "strategies": results,
    }


# ---------------------------------------------------------------------------
# Strategy adapters for the active PostgreSQL/pgvector pipeline
# ---------------------------------------------------------------------------
def _scope(case: Mapping[str, Any], user_id: str | None) -> tuple[str, list[str] | None]:
    resolved_user = str(case.get("user_id") or user_id or "")
    if not resolved_user:
        raise ValueError("A user_id is required for database-backed strategies.")
    raw_documents = case.get("document_ids")
    if raw_documents is None:
        documents = None
    else:
        documents = [str(value) for value in raw_documents]
    return resolved_user, documents


def dense_strategy(
    user_id: str | None = None, *, k: int = 30
) -> Callable[[Mapping[str, Any]], list[dict[str, Any]]]:
    from database.retrieval_repository import dense_search

    def retrieve(case: Mapping[str, Any]):
        scoped_user, documents = _scope(case, user_id)
        return dense_search(
            user_id=scoped_user,
            document_ids=documents,
            query=str(case["query"]),
            k=k,
        )

    return retrieve


def sparse_strategy(
    user_id: str | None = None, *, k: int = 30
) -> Callable[[Mapping[str, Any]], list[dict[str, Any]]]:
    from database.retrieval_repository import sparse_search

    def retrieve(case: Mapping[str, Any]):
        scoped_user, documents = _scope(case, user_id)
        return sparse_search(
            user_id=scoped_user,
            document_ids=documents,
            query=str(case["query"]),
            k=k,
        )

    return retrieve


def hybrid_strategy(
    user_id: str | None = None, *, k: int = 30
) -> Callable[[Mapping[str, Any]], list[dict[str, Any]]]:
    from tools.retrieval.RAG_tool import hybrid_retrieve_context

    def retrieve(case: Mapping[str, Any]):
        scoped_user, documents = _scope(case, user_id)
        return hybrid_retrieve_context(
            query=str(case["query"]),
            k=k,
            user_id=scoped_user,
            document_ids=documents,
        )

    return retrieve


def hybrid_rerank_strategy(
    user_id: str | None = None,
    *,
    k: int = 30,
    top_k: int = 10,
) -> Callable[[Mapping[str, Any]], list[dict[str, Any]]]:
    from tools.retrieval.reranker import rerank_candidates

    hybrid = hybrid_strategy(user_id, k=k)

    def retrieve(case: Mapping[str, Any]):
        candidates = hybrid(case)
        return rerank_candidates(
            query=str(case["query"]),
            candidates=candidates,
            top_k=top_k,
        )

    return retrieve


def groundedness(
    claim_support: Iterable[bool],
) -> float:
    """Supported answer claims divided by all verifiable answer claims."""
    support_results = list(claim_support)

    if not support_results:
        return 0.0

    return sum(support_results) / len(support_results)


def build_answer_relevance_prompt(
    question: str,
    answer: str,
) -> str:
    """Create a strict rubric prompt for an offline LLM-as-judge evaluation."""
    return f"""You are evaluating whether an answer addresses a user question.

Question:
{question}

Answer:
{answer}

Score answer relevance from 0.0 to 1.0.
1.0 means the answer directly and completely addresses the question.
0.5 means it is partially relevant or misses important requested information.
0.0 means it is irrelevant.

Return only one number between 0.0 and 1.0.
"""


def answer_relevance(
    question: str,
    answer: str,
    judge: Callable[[str], object],
) -> float:
    """
    Score answer relevance with an injected LLM judge.

    Keep this offline or sampled in production because it adds an LLM call.
    The `judge` callable receives the generated rubric prompt.
    """
    response = judge(
        build_answer_relevance_prompt(question, answer)
    )

    response_text = getattr(response, "content", str(response))
    number_match = re.search(
        r"(?:0(?:\.\d+)?|1(?:\.0+)?)",
        response_text,
    )

    if not number_match:
        raise ValueError(
            "LLM judge did not return a numeric relevance score."
        )

    return float(number_match.group(0))
