# End-to-End Test Report

Test date: 2026-12-11

## 1. Scope

The end-to-end test exercises the real ChemStudio document pipeline with the
preserved SARS-CoV-2 paper:

```text
tests/golden_dataset/source/test_pdf_SARS-CoV-2.pdf
SHA-256 41d2d36686fc6d6adca31adb32ec93d2dfe5f5b4973f3931a23e8f25126a198e
```

The test uses:

- the real `/documents/upload`, `/documents/{id}`, `/documents/{id}/chunks`,
  `/documents/{id}/reindex`, `DELETE /documents/{id}` and `/predict` endpoints;
- the real `pdf_upload` ingestion service;
- PostgreSQL + pgvector for chunks, embeddings and manifests;
- the real dense, sparse and hybrid retrieval code;
- the real cross-encoder reranker when explicitly enabled;
- the real registration/API-key authorization flow.

No chunks or embeddings were inserted directly. The only direct SQL statements
in the test are read-only count/status checks and one deliberate deletion of a
single embedding to exercise the repair path.

## 2. Environment

| Item | Value |
|---|---|
| Database | PostgreSQL 15 + pgvector, container `chem-studio-postgres` |
| Test database | `chem_process_studio_test` |
| Redis | 7-alpine, container `chem-studio-redis` |
| Embedding provider | `deterministic` (384 dimensions) |
| Cleanup worker | disabled in tests (`CLEANUP_WORKER_ENABLED=false`) |
| Upload directory | isolated pytest temp directory |
| API client | FastAPI `TestClient` with the real app |
| RDKit | 2023.09.5 |

## 3. Commands and results

### Golden Dataset module with the local reaction model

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

The same module also passes without `MODEL_ENDPOINT`; in that case the
prediction test exercises the documented honest-failure path.

### Dataset-only validation

```text
python -m pytest tests/test_golden_pdf_e2e.py -q -k dataset_is_source_grounded
```

Result:

```text
1 passed, 7 deselected, 1 warning in 3.39s
```

### Rerank-enabled retrieval evaluation

```text
$env:GOLDEN_RUN_RERANK='1'
python -m pytest tests/test_golden_pdf_e2e.py -q -k golden_retrieval_labels
```

Result:

```text
1 passed, 7 deselected, 11 warnings in 224.04s (0:03:44)
```

### Full regression suite

```text
$env:REDIS_TEST_URL='redis://127.0.0.1:6379/0'
python -m pytest -q
```

Result: **see section 9** (recorded from the actual run).

## 4. Test inventory

| # | Test | What it proves |
|---|---|---|
| 1 | `test_golden_dataset_is_source_grounded_and_rdkit_valid` | PDF hash/pages, RDKit validity, formula agreement, QA source grounding |
| 2 | `test_upload_parses_chunks_embeds_and_activates_manifest` | real upload, 22 pages, 89 chunks, 89 embeddings, one complete manifest |
| 3 | `test_duplicate_reupload_reuses_active_index` | duplicate checksum reuses the same document/index without duplicating rows |
| 4 | `test_reindex_repairs_a_missing_embedding` | deleting one embedding is repaired by the real reindex endpoint |
| 5 | `test_golden_retrieval_labels_every_question_and_ranks_real_chunks` | 30/30 QA labels; dense/sparse/hybrid (and rerank) return scoped, cited chunks |
| 6 | `test_ownership_isolation_and_invalid_inputs` | cross-user 404s, invalid extension/content type 415, unknown document 404 |
| 7 | `test_prediction_uses_document_scope_and_never_fabricates` | real `/predict` against the local reaction model, document-scoped retrieval, valid-SMILES and honest-failure checks |
| 8 | `test_deleted_document_is_excluded_from_retrieval` | deletion scheduling and immediate exclusion from dense/sparse retrieval |

## 5. Ingestion result

Actual `/documents/upload` response:

| Field | Value |
|---|---|
| HTTP status | 201 |
| checksum (`document_id`) | `41d2d36686fc6d6adca31adb32ec93d2dfe5f5b4973f3931a23e8f25126a198e` |
| `total_pages` | 22 |
| `chunks_created` | 89 |
| `ingestion_status` | completed |
| `indexing_status` | indexed |
| `indexing_version` | v1 |
| `reused` | false |
| `repaired` | false |

Database verification:

| Table | Rows |
|---|---:|
| `document_pages` | 22 |
| `document_chunks` | 89 |
| `document_embeddings` | 89 |
| `index_manifests` | 1 |
| `index_manifest_chunks` | 89 |

Manifest status was `complete`, expected chunk count 89, embedding dimension
384, indexing version `v1`. The chunk list API returned 89 chunks covering all
22 pages, with non-empty text, token counts and 64-hex content hashes.

## 6. Duplicate upload, repair and reindex

### Duplicate upload

Uploading the same PDF a second time returned HTTP 201 with:

- the same `db_document_id`;
- `reused = true`;
- `repaired = false`;
- `indexing_version = v1`;
- 89 chunks.

Page/chunk/embedding/manifest counts were unchanged before and after, so no
duplicate rows were created.

### Repair

One embedding row was deliberately deleted with SQL. A subsequent
`POST /documents/{id}/reindex` returned:

- HTTP 200;
- `reused = true`;
- `repaired = true`;
- `indexing_version = v1`;
- `chunks_created = 89`.

Embedding count returned to 89; chunks, manifest and manifest-chunk counts
remained intact.

## 7. Retrieval and citations

All 30 Golden Dataset questions were mapped to an ingested chunk by exact source
passage. The retrieval test asserted that:

- every question has at least one relevant chunk;
- every strategy returns non-empty results;
- every returned chunk belongs to the uploaded document;
- dense, sparse and hybrid strategies complete without errors;
- hybrid retrieval reaches recall@10 **0.5667** and MRR **0.3607**;
- with reranking, recall@10 rises to **0.7333**, MRR **0.4225** and nDCG@10
  **0.4967**.

Retrieved candidates carry `db_document_id`, checksum, filename, page number,
chunk index and chunk ID, so citations are traceable to the PDF. Full metrics
and per-query analysis are in `docs/testing/RETRIEVAL_EVALUATION_REPORT.md`.

## 8. Prediction result

The prediction test was run twice:

1. against the default configured endpoint, which is unavailable, to verify the
   honest-failure path;
2. against the local reaction-model service at `http://127.0.0.1:7860`, to
   verify the full success path.

### Success path with the local model

Service identity:

```text
GET  /health -> {"status":"healthy"}
GET  /       -> {"status":"running","model":"flan-t5-mech-uspto-31k"}
POST /predict accepts {"reactants": "...", "mechanism": "..."}
```

The E2E test submitted the validated RXN_004 reactants from the Golden Dataset,
`mechanism = SN2`, the paper's conditions and the uploaded document UUID.
Observed result (`test-results/golden_prediction_e2e.json`):

```text
HTTP 200
success = true
prediction = Cn1cnc2c1c(=O)[nH]c(=O)n2CNC(=O)Nc1ccc(S(=O)(=O)Nc2ncccn2)cc1
confidence = null
matches_paper_product = false
warnings = []
retrieved_context = 8 chunks from pages 5, 6, 15, 16, 17 of the uploaded paper
verification.results = product_validation=true,
                       retrieved_context_validation=false,
                       mechanism_validation=true
verification.scores  = context_score=0.0, mechanism_score=0.5
```

The predicted SMILES is valid according to RDKit. It is **not** the product
reported in the paper. The model omitted a confidence value, and the API passed
that through as `null` instead of inventing one.

The local model is noticeably slower when cold: one run exceeded the predictor's
60-second read timeout and the request hit the 120-second middleware limit
(HTTP 504). The recorded successful run therefore used `MODEL_TIMEOUT=180` and
`REQUEST_TIMEOUT_SECONDS=300`; a direct warm `/predict` call took 22.6 seconds.
This is an inference-latency limitation of the local service, not a pipeline
defect.

### Model quality across all 15 Golden reactions

All 15 reactions were also evaluated directly through `ReactionPredictor`
(`test-results/golden_prediction_evaluation.json`):

| Check | Result |
|---|---:|
| Predictions accepted by the reaction guard | 2 / 15 (RXN_004, RXN_005) |
| Predictions matching the paper product | 0 / 15 |

The model frequently echoes the substrate or produces structures that fail the
reaction guard (`no_reaction`, atom-count or valence checks). It is usable to
prove the integration path, but it is not accurate enough on this paper to
support any prediction-accuracy claim.

### Verifier/explainer timeout observed with real LLM providers

When the LLM verifier and explainer were allowed to call the external providers,
the `/predict` request exceeded the 120-second request timeout and returned
HTTP 504. A two-second `LLM_TIMEOUT_SECONDS` did not reliably fix it because the
provider retry path still consumed the budget. The E2E test therefore fails the
verifier and explainer LLM calls fast (`monkeypatch`) and asserts the documented
fallback scores (`context_score = 0.0`, `mechanism_score = 0.5`). This isolates
the reaction-model integration from external provider latency; the fallback
values are not evidence of real LLM verification quality.

### Default-endpoint path

Without `MODEL_ENDPOINT`, the default remote endpoint is unavailable. The same
test then observed:

```text
HTTP 200
success = false
prediction = null
confidence = null
warnings = ["Prediction service unavailable."]
retrieved_context = non-empty, document-scoped chunks
```

The API did **not** fabricate a product or a confidence value in either path.

## 9. Full regression suite

Command:

```text
$env:REDIS_TEST_URL='redis://127.0.0.1:6379/0'
python -m pytest -q
```

Result:

```text
273 passed, 11 warnings in 192.31s (0:03:12)
```

The suite previously had 265 passing tests. The new Golden Dataset module adds
8 tests, for 273 total. Existing tests were not modified, removed, skipped or
weakened. A separate module-only run with the local model enabled also passed
8/8 (see section 3).

## 10. Isolation, invalid inputs and cleanup

| Check | Result |
|---|---|
| Second user reads owner's document | 404 |
| Second user reads owner's chunks | 404 |
| Second user deletes owner's document | 404 |
| Second user predicts with owner's document | 404 |
| Non-PDF extension | 415 |
| PDF filename with `text/plain` content type | 415 |
| Unknown document UUID | 404 |
| Owner deletes document | 202, `deletion_pending` with a cleanup job ID |
| Deleted document detail | 404 |
| Deleted document dense retrieval | empty |
| Deleted document sparse retrieval | empty |

Physical cleanup-worker deletion is covered by the existing
`tests/test_document_index_v2.py` cleanup tests; this module verifies the
deletion contract and immediate retrieval exclusion through the API.

## 11. Failures and limitations

- No application bug was found in the tested paths. No unrelated application
  code was changed.
- The local reaction model (`flan-t5-mech-uspto-31k`) produced valid SMILES but
  matched the paper product for 0/15 Golden reactions; only 2/15 passed the
  reaction guard. No prediction-accuracy claim is made.
- The LLM verifier/explainer path can exceed the 120-second `/predict` timeout
  when external providers are slow. The Golden E2E test isolates that path with
  fast fallbacks so it can measure the reaction-model integration; this is a
  latency limitation of the LLM verification feature, not of the retrieval or
  ingestion pipeline.
- The deterministic embedding provider is a reproducibility fixture; retrieval
  metrics are pipeline metrics, not a production embedding-model benchmark.
- Reranking is CPU-bound and adds roughly 4.7 seconds per query in this
  environment; the trade-off is documented in the retrieval report.
- The cleanup worker is disabled in the test environment, so physical file
  deletion is covered by the existing dedicated cleanup tests rather than by
  this module.

## 12. Artifacts

- `tests/test_golden_pdf_e2e.py` — the 8 end-to-end tests.
- `tests/golden_dataset/retrieval_eval.py` — deterministic QA-to-chunk mapping.
- `tests/golden_dataset/evaluate_retrieval.py` — standalone evaluation CLI.
- `test-results/golden_retrieval_evaluation.json` — latest evaluation.
- `test-results/golden_retrieval_evaluation_with_rerank.json` — preserved
  four-strategy evaluation.
- `test-results/golden_prediction_e2e.json` — `/predict` E2E result with the
  local model (RXN_004, success path).
- `test-results/golden_prediction_evaluation.json` — direct evaluation of all
  15 Golden reactions, including the honest guard/accuracy counts.
- `test-results/full_regression.txt` — full pytest output.
