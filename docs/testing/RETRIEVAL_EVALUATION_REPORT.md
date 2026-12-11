# Retrieval Evaluation Report

## 1. Scope

This report measures the ChemStudio retrieval pipeline on the Golden Dataset
built from:

```text
tests/golden_dataset/source/test_pdf_SARS-CoV-2.pdf
```

- Ingested document: 22 pages, 89 chunks, 89 embeddings.
- Retrieval QA: 30 questions, each labelled with exactly one relevant chunk.
- Embedding provider in the test environment: `deterministic` (384-dimensional
  hashing embeddings).
- Vector store: PostgreSQL + pgvector.
- Sparse retrieval: PostgreSQL full-text/BM25.
- Hybrid retrieval: reciprocal rank fusion (RRF) of dense and sparse results.
- Reranking: `cross-encoder/ms-marco-MiniLM-L-6-v2` over the fused candidates.

The deterministic embedding provider is a test fixture that makes ingestion and
ranking reproducible without downloading a model. It is **not** a semantic
embedding-quality benchmark. The sparse and hybrid numbers are the most
representative of the pipeline's retrieval logic; dense numbers should be read
as a deterministic placeholder.

## 2. Labelling method

The paper has no retrieval annotations. Labels were derived deterministically:

1. Reconstruct each PDF page from its chunks in `chunk_index` order.
2. Remove whitespace and lowercase both the page and the stored source passage.
3. Locate the exact passage in the page.
4. Label every chunk whose character span overlaps the passage.

Result: **30/30 questions labelled**, one relevant chunk each. The mapper fails
loudly on a missing passage and never guesses from keyword overlap. The code is
in `tests/golden_dataset/retrieval_eval.py`.

## 3. Metrics

Definitions used by `tools/retrieval/evaluation.py`:

- **Precision@k** = relevant retrieved in the first k / k. Because each query
  has one relevant chunk, the maximum possible P@5 is 0.20 and P@10 is 0.10.
- **Recall@k** = relevant retrieved in the first k / all relevant chunks.
- **MRR** = mean reciprocal rank of the first relevant result over the full
  returned list.
- **nDCG@10** = normalized discounted cumulative gain at 10.
- **Latency** = wall-clock time per query, including the strategy call.

### Final four-strategy run

Artifact: `test-results/golden_retrieval_evaluation_with_rerank.json`

| Strategy | P@5 | R@5 | P@10 | R@10 | MRR | nDCG@10 | Mean latency |
|---|---:|---:|---:|---:|---:|---:|---:|
| dense | 0.0800 | 0.4000 | 0.0600 | 0.6000 | 0.3181 | 0.3750 | 7.36 ms |
| sparse | 0.0867 | 0.4333 | 0.0467 | 0.4667 | 0.3307 | 0.3471 | 26.11 ms |
| hybrid | 0.0867 | 0.4333 | 0.0567 | 0.5667 | 0.3607 | 0.4003 | 30.58 ms |
| **hybrid + rerank** | **0.1267** | **0.6333** | **0.0733** | **0.7333** | **0.4225** | **0.4967** | **4,761.32 ms** |

Leaderboard by nDCG@10:

1. `hybrid_rerank` — 0.4967
2. `hybrid` — 0.4003
3. `dense` — 0.3750
4. `sparse` — 0.3471

### Latency detail

| Strategy | mean | p50 | p95 | max |
|---|---:|---:|---:|---:|
| dense | 7.36 ms | 5.30 ms | 8.97 ms | 58.45 ms |
| sparse | 26.11 ms | 26.37 ms | 29.46 ms | 32.46 ms |
| hybrid | 30.58 ms | 30.67 ms | 35.57 ms | 47.69 ms |
| hybrid + rerank | 4,761.32 ms | 4,631.52 ms | 5,643.11 ms | 12,801.41 ms |

Reranking improves every ranking metric but costs roughly two orders of
magnitude more latency on CPU. That trade-off should be explicit in any
production configuration.

## 4. Interpretation

- Reranking produced the strongest result: **73.3% recall@10**, **0.4225 MRR**
  and **0.4967 nDCG@10**.
- Hybrid RRF improved over both individual retrievers on MRR and nDCG, which is
  the intended effect of fusing dense and sparse candidates.
- Recall@10 is higher than recall@5 for every strategy, so the correct chunk is
  often present in the candidate set but not at the very top. Reranking is the
  main lever that moves it upward.
- Absolute precision is low by construction: with one relevant chunk per
  question, P@10 = 0.06 means an average of 0.6 relevant chunks in the top 10,
  not that 94% of retrieved text is unrelated. Recall and MRR are the more
  informative metrics for this label design.
- The deterministic dense embeddings are not semantically trained. A production
  embedding model should be expected to change the dense and hybrid numbers;
  this report makes no claim that the current dense scores represent model
  quality.

### Queries hybrid missed at rank ≤10

The hybrid strategy failed to place the labelled chunk in the returned list for:

- QA_002 — selected SARS-CoV-2 protein targets
- QA_009 — Mpro and RdRp IC50 values of 9a
- QA_011 — FRET and TR-FRET assay formats
- QA_020 — preparation of 8-bromotheophylline
- QA_022 — synthesis of 12a
- QA_025 — mechanism for formation of 19

These are not silently excluded: they contribute zero to MRR/nDCG, which is why
the aggregate is modest. Reranking recovers part of this gap (R@10 0.7333), but
not all of it.

## 5. Commands and actual results

Default evaluation (dense, sparse, hybrid):

```text
$env:MODEL_ENDPOINT='http://127.0.0.1:7860'
$env:MODEL_TIMEOUT='180'
$env:REQUEST_TIMEOUT_SECONDS='300'
$env:REDIS_TEST_URL='redis://127.0.0.1:6379/0'
python -m pytest tests/test_golden_pdf_e2e.py -q
```

Result:

```text
8 passed, 11 warnings in 195.25s (0:03:15)
```

The model-specific timeout settings do not affect retrieval; they are needed
only because the local reaction model can exceed the default 60-second read
timeout when cold.

Rerank-enabled evaluation:

```text
$env:GOLDEN_RUN_RERANK='1'
python -m pytest tests/test_golden_pdf_e2e.py -q -k golden_retrieval_labels
```

Result:

```text
1 passed, 7 deselected, 11 warnings in 224.04s (0:03:44)
```

The rerank-enabled run wrote the final artifact used above.

Standalone CLI for an already-ingested document:

```text
python tests/golden_dataset/evaluate_retrieval.py `
  --user-id <user-uuid> `
  --document-id <document-uuid> `
  --rerank
```

It reads existing chunks, never inserts embeddings, and writes
`test-results/golden_retrieval_evaluation.json`.

## 6. Artifacts

- `test-results/golden_retrieval_evaluation.json` — latest pytest evaluation
  (dense/sparse/hybrid, or all four when `GOLDEN_RUN_RERANK=1`).
- `test-results/golden_retrieval_evaluation_with_rerank.json` — preserved
  four-strategy run used for the table above.
- `tests/golden_dataset/retrieval_eval.py` — deterministic QA-to-chunk mapper.
- `tests/golden_dataset/evaluate_retrieval.py` — standalone CLI.
- `tests/test_golden_pdf_e2e.py` — integration test that performs the
  evaluation against the real ingested document.

No metric in this report is estimated or fabricated. Values are copied from the
JSON artifact produced by the commands above.
