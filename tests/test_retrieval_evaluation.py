"""Pure retrieval-evaluation metrics and strategy comparison tests."""

from __future__ import annotations

import math

import pytest

from tools.retrieval.evaluation import (
    compare_strategies,
    evaluate_cases,
    mean_reciprocal_rank,
    ndcg_at_k,
    precision_at_k,
    recall_at_k,
    reciprocal_rank,
)


def test_precision_and_recall_at_k_use_a_fixed_k_denominator():
    retrieved = ["a", "b", "c", "d"]
    relevant = ["a", "c"]

    assert precision_at_k(retrieved, relevant, 2) == 0.5
    assert precision_at_k(retrieved, relevant, 4) == 0.5
    # An empty/short result list is penalized rather than treated as perfect.
    assert precision_at_k(["a"], relevant, 2) == 0.5
    assert recall_at_k(retrieved, relevant, 2) == 0.5
    assert recall_at_k(retrieved, relevant, 4) == 1.0


def test_precision_does_not_double_count_duplicate_chunks():
    assert precision_at_k(["a", "a", "b"], ["a", "b"], 3) == pytest.approx(2 / 3)
    assert precision_at_k(["a", "a"], ["a"], 2) == 0.5


def test_mrr_averages_empty_and_successful_queries():
    assert mean_reciprocal_rank(
        [
            (["b", "a"], ["a"]),
            (["c"], ["a"]),
            (["a"], ["a"]),
        ]
    ) == pytest.approx((0.5 + 0.0 + 1.0) / 3)
    assert mean_reciprocal_rank([]) == 0.0
    assert reciprocal_rank([], ["a"]) == 0.0


def test_ndcg_matches_hand_computed_binary_value():
    # DCG = 1/log2(2) + 0/log2(3) + 1/log2(4) = 1.5
    # IDCG = 1/log2(2) + 1/log2(3) = 1.630929753...
    expected = 1.5 / (1.0 + 1.0 / math.log2(3))
    assert ndcg_at_k(["a", "x", "b"], ["a", "b"], 3) == pytest.approx(expected)
    assert ndcg_at_k(["x"], ["a"], 3) == 0.0
    assert ndcg_at_k(["a"], ["a"], 0) == 0.0


def test_ndcg_supports_graded_relevance():
    assert ndcg_at_k(["a", "b"], {"a": 3.0, "b": 0.0}, 2) == pytest.approx(1.0)
    # Swapping a highly relevant result behind a non-relevant one must reduce
    # nDCG, even though both results are returned.
    high_first = ndcg_at_k(["a", "b"], {"a": 3.0, "b": 1.0}, 2)
    low_first = ndcg_at_k(["b", "a"], {"a": 3.0, "b": 1.0}, 2)
    assert high_first > low_first


def test_evaluate_cases_reports_metrics_and_latency():
    cases = [
        {"case_id": "one", "query": "q1", "relevant_chunk_ids": ["a"]},
        {"case_id": "two", "query": "q2", "relevant_chunk_ids": ["b"]},
    ]

    def retrieve(case):
        return [{"chunk_id": case["relevant_chunk_ids"][0]}, "extra"]

    report = evaluate_cases(cases, retrieve, k_values=(1, 2))
    aggregate = report["aggregate"]
    assert aggregate["cases"] == 2
    assert aggregate["precision@1"] == 1.0
    assert aggregate["recall@1"] == 1.0
    assert aggregate["mrr"] == 1.0
    assert aggregate["ndcg@1"] == 1.0
    assert aggregate["latency"]["count"] == 2.0
    assert aggregate["latency"]["max_ms"] >= 0.0
    assert len(report["per_case"]) == 2


def test_evaluate_cases_rejects_incomplete_fixtures():
    with pytest.raises(ValueError):
        evaluate_cases([], lambda case: [])
    with pytest.raises(ValueError):
        evaluate_cases(
            [{"query": "missing labels"}],
            lambda case: [],
            k_values=(5,),
        )
    with pytest.raises(ValueError):
        evaluate_cases(
            [{"query": "q", "relevant_chunk_ids": ["a"]}],
            lambda case: [],
            k_values=(0,),
        )


def test_compare_strategies_scores_identical_cases_and_isolates_errors():
    cases = [{"case_id": "1", "query": "q", "relevant_chunk_ids": ["a"]}]

    def good(case):
        return ["a", "b"]

    def weaker(case):
        return ["b", "a"]

    def broken(case):
        raise RuntimeError("embedding backend offline")

    report = compare_strategies(
        cases,
        {"good": good, "weaker": weaker, "broken": broken},
        k_values=(1, 2),
    )
    assert report["leaderboard"][0]["strategy"] == "good"
    assert report["leaderboard"][1]["strategy"] == "weaker"
    assert report["strategies"]["broken"]["error"] == "RuntimeError"
    assert "aggregate" not in report["strategies"]["broken"]
