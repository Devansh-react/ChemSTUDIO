# Chem Process Studio Retrieval Architecture V2

> Status: implemented. Document storage, indexing, and retrieval are now backed
> by PostgreSQL with the pgvector extension. This document describes the
> behavior currently present in the repository.

## 1. Purpose

Retrieval V2 supplies chemistry literature evidence to the reaction prediction,
verification, and explanation agents. It is designed for uploaded PDF documents
and keeps every piece of evidence traceable to its source document, page, and
chunk.

The architecture addresses the main weaknesses of the earlier Chroma + JSON
BM25 pipeline:

- per-user isolation was enforced by application filters, not database
  constraints;
- duplicate detection was global by checksum, so identical PDFs could not be
  owned independently by two users;
- index versions could not be rebuilt without taking the active index offline;
- a missing embedding had no durable record to repair from;
- deletion was best-effort and could leave orphaned chunks or files;
- a local JSON index was not safe for multi-process deployment.

## 2. Architecture at a glance

```mermaid
flowchart TD
    A[PredictionRequest] --> B[POST /documents/upload or document_ids]
    B --> C[PDF validation and user-owned storage]
    C --> D[PDF loader]
    D --> E[Page-aware chunker]
    E --> F[Deterministic chunk IDs]
    F --> G[PostgreSQL pages and chunks]
    G --> H[Index manifest]
    G --> I[FastEmbed embeddings]
    I --> J[(pgvector document_embeddings)]

    K[Validated reaction state] --> L[Chemistry-aware query builder]
    L --> M[pgvector cosine search]
    L --> N[PostgreSQL full-text search]
    M --> O[Reciprocal Rank Fusion]
    N --> O
    O --> P[Cross-encoder reranker]
    P --> Q[Top cited context]
    O --> R[RRF fallback]
    R --> Q
    Q --> S[Verifier and predictor state]
```

The retrieval path has two phases:

1. **Ingestion** validates, stores, chunks, embeds, and versions one document in
   PostgreSQL.
2. **Query-time retrieval** searches both indexes, fuses rankings, reranks the
   candidates, and writes cited evidence into the shared workflow state.

## 3. End-to-end request flow

### 3.1 API entry point

New clients upload a PDF first:

```http
POST /documents/upload
Content-Type: multipart/form-data
```

The response includes `db_document_id` (a database UUID) and `document_id` (the
checksum identity kept for client compatibility). The UUID is the only value
accepted for authorization and retrieval:

```json
{
  "reactants": "CCO.CCBr",
  "mechanism": "SN2",
  "conditions": {
    "solvent": "DMF",
    "temperature": "room temperature"
  },
  "document_ids": ["6f1c6a8e-4f3d-4f6b-9a2f-2d7a1c9e5b10"]
}
```

`POST /predict` resolves each UUID server-side, verifies ownership, rejects
pending-deletion or non-indexed documents, and passes only authorized UUIDs into
retrieval. Checksums are response metadata only and are never used as
authorization keys.

Legacy `pdf_context` filesystem paths are disabled by default. They are accepted
only when `ALLOW_LEGACY_PDF_CONTEXT=true`, restricted to
`PDF_CONTEXT_ALLOWED_ROOTS`, and are intended for development.

### 3.2 Supervisor workflow

For a prediction intent, the current sequence is:

```text
validator -> retriever -> pre_review -> predictor -> verifier -> explainer
```

The validator canonicalizes the reaction input before the retriever builds its
query. Retrieval therefore receives the best available form of the molecule:
`canonical_smiles`, then the original `smiles`, then `Not provided`.

When no document is successfully authorized, the retriever returns an empty
context and marks external document availability as false. The rest of the
workflow can continue without fabricated literature evidence.

## 4. Ingestion pipeline

### 4.1 Upload validation and ownership

`POST /documents/upload` enforces, in order:

- write scope on the API key;
- per-IP upload rate limit;
- per-user document count and storage quotas;
- PDF content type, `.pdf` suffix, `%PDF-` signature, and maximum size
  (`MAX_PDF_UPLOAD_BYTES`, default 20 MiB).

The file is streamed to a temporary `.part` file under the authenticated user's
directory, then atomically renamed. A rejected or failed upload removes its
temporary file and does not create a document row. Storage keys are relative to
the upload root and are resolved through `resolve_storage_path(user_id, key)`,
which rejects any path that escapes the user's namespace.

### 4.2 PDF loading and identity

`pdf_loader`:

- resolves and verifies the user-owned path;
- accepts only `.pdf` files;
- extracts pages with `PyPDFLoader`;
- computes a SHA-256 checksum over the file bytes;
- attaches checksum, filename, page, and total-page metadata to every page.

The checksum identifies the bytes, not ownership. Duplicate detection is scoped
by the partial unique index
`uq_documents_user_checksum_active (user_id, checksum_sha256) WHERE deleted_at IS NULL`.
Two users can upload the same PDF and receive two independent document UUIDs,
chunk rows, embeddings, and files. After a soft deletion, the same user may
upload the same PDF again.

### 4.3 Page-aware chunking

`text_splitter` first treats each non-empty PDF page as a section, then applies a
recursive character splitter:

| Setting | Current value |
| --- | ---: |
| Chunk size | 1,200 characters |
| Chunk overlap | 150 characters |
| Separators | paragraph, line, sentence, semicolon, comma, word |
| Chunking version | `page-aware-v1` |

Every chunk retains source and page metadata and adds a global chunk index, an
in-page chunk index, a content hash, and its character count.

### 4.4 Deterministic chunk IDs

`build_deterministic_chunk_id` hashes:

```text
user_id | document_id | indexing_version | chunk_index | content_hash | chunk_id_version
```

The user and document UUIDs make collisions across users impossible, and the
indexing version keeps a staged rebuild independent from the active index.
`CHUNK_ID_VERSION` is part of the hash so an ID-scheme change forces a new
version instead of silently reusing old rows.

### 4.5 PostgreSQL index schema

| Table | Responsibility |
| --- | --- |
| `documents` | Ownership, checksum, storage key, ingestion/indexing state, active `indexing_version`. |
| `document_pages` | Extracted page text, reusable by rebuilds that only change the embedding model. |
| `document_chunks` | Chunk text, page number, section heading, content hash, indexing version, deterministic `chunk_id`. |
| `document_embeddings` | `vector(384)` embedding plus model, revision, dimension, and indexing version. HNSW cosine index. |
| `index_manifests` | Fingerprint, embedding identity, expected chunk count, status, verification timestamp. |
| `index_manifest_chunks` | Expected chunk IDs per manifest, used to detect and repair missing embeddings. |
| `cleanup_jobs` | Retryable deletion work with attempts and next-attempt timestamps. |

Composite foreign keys enforce `(document_id, user_id)` consistency across pages,
chunks, embeddings, and manifests. The embedding dimension is validated against
`EMBEDDING_DIMENSION` (384 for `BAAI/bge-small-en-v1.5`).

### 4.6 Versioning, verification, and activation

`indexing_fingerprint()` hashes the parser, preprocessing, chunking, and
embedding configuration. A change produces a new `vN` indexing version.

- **Unchanged fingerprint, healthy index:** ingestion reuses the existing
  document and, if needed, repairs missing embeddings from stored chunks.
- **Changed fingerprint:** ingestion stages a new version while the current
  document version remains active and retrievable.
- **Verification:** activation requires the manifest fingerprint to match, every
  expected chunk to have exactly one embedding, and every embedding to match the
  active model, revision, dimension, and indexing version.
- **Activation:** the document row switches to the new `indexing_version`
  atomically. Older rows remain in the database until cleanup; retrieval filters
  `e.indexing_version = d.indexing_version`, so they are never mixed.
- **Failure:** a staged rebuild that fails leaves the old active version online
  and marks the document `repair_required` only when no verified version exists.

### 4.7 Repair without reprocessing

A manifest records every expected chunk ID. If an embedding is missing or its
metadata does not match, ingestion re-embeds the existing chunk text and leaves
the PDF parser out of the loop. This makes repair cheap and deterministic and
avoids re-extracting a large PDF for a transient embedding failure.

## 5. Query-time retrieval

### 5.1 Chemistry-aware query construction

The retriever creates one shared query for both engines containing:

- canonical or original reactant SMILES;
- requested or predicted mechanism;
- sorted reaction conditions;
- an evidence-oriented instruction covering experimental evidence, comparable
  reactions, compatible conditions, mechanisms, and reported products.

Using the same query for dense and sparse search makes the rankings comparable at
the candidate level and avoids divergent retrieval intent.

### 5.2 Document scoping and isolation

Both search functions take `user_id` and an optional list of authorized document
UUIDs. The scope is applied inside SQL:

```sql
WHERE e.user_id = :user_id
  AND d.user_id = :user_id
  AND d.deleted_at IS NULL
  AND d.deletion_status = 'active'
  AND d.ingestion_status = 'completed'
  AND d.indexing_status = 'indexed'
  AND e.indexing_version = d.indexing_version
  AND e.embedding_model = :embedding_model
  AND e.embedding_model_revision = :embedding_model_revision
  AND e.document_id IN (:document_ids)
```

Retrieval fails closed when no authenticated user is available. Unknown,
malformed, foreign, unindexed, or pending-deletion document UUIDs produce no
results; they are never treated as a checksum or a filename.

### 5.3 Candidate generation

| Stage | Count |
| --- | ---: |
| Dense candidates | 40 |
| Sparse candidates | 40 |
| RRF candidates | 30 |
| Final context | 8 |
| RRF constant | 60 |

**Dense search** orders by pgvector cosine distance:

```sql
ORDER BY e.embedding <=> CAST(:query_vector AS vector)
```

The HNSW index uses `vector_cosine_ops`, which keeps semantic search fast as the
table grows.

**Sparse search** uses PostgreSQL full-text search over stored chunk text:

```sql
to_tsvector('simple', c.chunk_text)
  @@ websearch_to_tsquery('simple', :ts_query)
ORDER BY ts_rank_cd(...) DESC
```

The query builder turns the chemistry-aware text into OR-joined terms rather
than strict AND matching, so a query with many conditions can still retrieve
partially matching evidence. The `simple` dictionary avoids stemming that would
mangle reagent and abbreviation tokens.

### 5.4 Reciprocal Rank Fusion

RRF combines positions rather than raw scores:

$$
\operatorname{RRF}(d) = \sum_{r \in R(d)} \frac{1}{60 + r}
$$

where $R(d)$ contains the rank of chunk $d$ in each retrieval result set.

Cosine distance and `ts_rank_cd` have different scales and meanings. A chunk
that ranks well in both engines naturally moves up, while a strong result from
only one engine remains eligible. Fused candidates retain `dense_rank` and
`bm25_rank`; the latter name is preserved for workflow-state compatibility even
though the sparse engine is now PostgreSQL FTS.

### 5.5 Cross-encoder reranking

The top 30 RRF candidates are scored as complete `(query, chunk)` pairs by a
lazy-loaded `sentence-transformers` `CrossEncoder`.

- Default model: `cross-encoder/ms-marco-MiniLM-L-6-v2`.
- Final output: up to 8 candidates.
- The reranker score and reranker rank are retained in the result.
- Model loading is deferred until the first retrieval that needs it.

This second-stage model can inspect the query and passage together, which is
more precise than comparing independently computed embeddings. It is applied to
a small candidate set to control latency and memory usage.

### 5.6 Graceful fallback

If one engine fails, the other engine still produces candidates. If the
cross-encoder cannot load or score, the retriever returns the first eight RRF
candidates and adds a warning to the workflow state. Retrieval therefore degrades
from reranked hybrid search to fused hybrid search or single-engine search
instead of failing the entire prediction request.

An in-process LRU-style cache stores up to 128 fused result sets keyed by user,
document scope, query, and candidate counts. Successful ingestion clears it.

## 6. Retrieval state contract

The retriever writes the following fields into `ReactionState`:

```json
{
  "external_doc_available": true,
  "retrieved_context": [
    {
      "chunk_id": "sha256...",
      "content": "...",
      "source": "reaction-study.pdf",
      "page": 4,
      "section": null,
      "metadata": {
        "document_id": "sha256-checksum",
        "db_document_id": "6f1c6a8e-4f3d-4f6b-9a2f-2d7a1c9e5b10",
        "indexing_version": "v2",
        "chunking_version": "page-aware-v1"
      },
      "retrieval": {
        "rrf_rank": 1,
        "rrf_score": 0.0315,
        "dense_rank": 2,
        "bm25_rank": 5,
        "reranker_rank": 1,
        "reranker_score": 3.2
      }
    }
  ]
}
```

This contract improves observability: downstream agents receive evidence and
its provenance, while operators can inspect which retriever and rank produced
each chunk. The checksum remains useful for display and de-duplication, but the
database UUID is the authorization key.

## 7. Improvements delivered in V2

### Retrieval quality

- **Hybrid dense plus sparse search:** pgvector cosine similarity combined with
  PostgreSQL full-text ranking.
- **Rank-based fusion:** avoids invalid arithmetic between incompatible score
  scales.
- **Cross-encoder reranking:** improves final ordering by reading each query and
  chunk pair jointly.
- **Chemistry-aware query context:** includes structure, mechanism, and
  conditions rather than searching only the raw SMILES.
- **Page-aware chunking:** preserves experimentally meaningful page boundaries.

### Correctness and isolation

- **Database-enforced ownership:** composite `(document_id, user_id)` foreign
  keys and SQL-level `user_id` filters protect every read and write.
- **Per-user duplicate detection:** `UNIQUE(user_id, checksum_sha256)` for live
  documents; identical PDFs across users are fully independent.
- **Deterministic chunk identity:** includes user, document, version, position,
  and content hash.
- **Manifest-driven repair:** missing embeddings are regenerated from stored
  chunks without re-parsing the PDF.
- **Staged, verified rebuilds:** a new version becomes active only after all
  expected embeddings are present and match the active model identity.
- **Explicit empty-context behavior:** absence of authorized documents is
  represented rather than masked by unrelated corpus results.

### Reliability and operations

- **Soft, retryable deletion:** documents leave retrieval immediately, then a
  `cleanup_jobs` row removes embeddings, chunks, pages, manifests, and the file
  with bounded retries and exponential backoff.
- **Background cleanup worker:** `services/cleanup_worker.py` polls
  `cleanup_jobs`, atomically claims work with `FOR UPDATE SKIP LOCKED`, renews a
  lease while running, recovers expired leases, and reaps already-exhausted
  jobs. It can run inside every API process or as
  `python scripts/run_cleanup_worker.py`.
- **Worker health:** `/health/worker` reports running/disabled/stale/degraded
  state, last poll and success timestamps, counters, and the last error type.
- **Shared rate limiting:** with `REDIS_URL`, upload/predict limits and login
  lockout use Redis sorted sets and Lua scripts so all API workers share state.
  `RATE_LIMIT_REDIS_FAILURE_MODE=fallback` keeps local enforcement during an
  outage; `closed` returns 503 for protected requests instead.
- **Bounded query cache:** stores up to 128 hybrid result sets and is invalidated
  after ingestion.
- **Lazy reranker loading:** startup does not require loading the cross-encoder.
- **RRF fallback:** a reranker or single-engine outage preserves useful
  retrieval.
- **Ingestion diagnostics:** each document reports success, errors, page count,
  chunk count, indexing version, and repair status.
- **Audit logging:** uploads, deletions, cleanup completion, retention
  deletion, and legacy-path rejections are recorded in `audit_logs`.
- **Index retention:** `services/index_retention_service.py` reports inactive
  versions before deletion and only removes versions that are old enough,
  outside the keep window, not active, not rebuilding, and not pending or
  repair-required. `scripts/run_index_retention.py` is dry-run by default.

### Evaluation readiness

`tools/retrieval/evaluation.py` provides dependency-free offline metrics:

- Precision@K and Recall@K;
- MRR across queries;
- nDCG@K with binary or graded relevance;
- per-query and aggregate latency (mean, p50, p95, max);
- context relevance, groundedness, and an injected LLM answer-relevance judge.

`evaluate_cases` and `compare_strategies` run labeled cases against arbitrary
retrievers and keep failures visible instead of scoring them as zero. Strategy
adapters cover dense, sparse, hybrid RRF, and hybrid plus reranking.
`scripts/run_retrieval_evaluation.py` reads a JSON fixture of queries and
relevant chunk IDs and writes a JSON report. A committed chemistry benchmark
with reviewed labels is still required before claiming production retrieval
quality; synthetic metric tests do not substitute for that dataset.

## 8. Failure behavior and boundaries

| Condition | Current behavior |
| --- | --- |
| No authenticated user | Retrieval fails closed and returns no candidates |
| Unknown or foreign document UUID | Excluded by SQL scope; no candidates |
| Document pending deletion | Excluded from retrieval immediately |
| Missing PDF list | Empty context; workflow continues |
| Invalid or unreadable PDF | Per-file failure recorded; no document row retained |
| No searchable chunks | That file fails ingestion |
| No matching chunks | Empty context and warning |
| Dense engine unavailable | Sparse FTS candidates still returned |
| Sparse engine unavailable | Dense candidates still returned |
| Reranker unavailable | Top RRF candidates returned with a warning |
| Missing embedding detected | Repaired from stored chunks under the same manifest |
| Staged rebuild fails | Previous verified version stays active |

The retriever does not claim that a retrieved passage proves a prediction. The
verifier remains responsible for checking product validity, mechanism alignment,
and context alignment before the result is presented.

## 9. Current limitations and next engineering steps

- The cleanup worker runs inside each API process by default. For strict
  process separation, disable it there and run
  `scripts/run_cleanup_worker.py` as a supervised service. Retry exhaustion is
  visible in `cleanup_jobs`, `/health/worker`, and document `cleanup_failed`
  state, but no alerting integration is included.
- Redis is required for truly shared limits. Without `REDIS_URL`, limits and
  login lockout are process-local. In `fallback` mode a Redis outage temporarily
  weakens limits to per-process enforcement; use `closed` when fail-closed
  behavior is required.
- The embedding and reranker models are downloaded/loaded locally; model
  pinning, warmup, and resource monitoring are still needed for deployment.
- PDF extraction is text-based and does not yet robustly handle scanned pages,
  figures, chemical structures, or complex tables.
- Chunk size, overlap, candidate counts, and thresholds are configuration
  constants rather than values tuned against a labeled benchmark.
- Evaluation code and strategy comparison are implemented, but no committed
  chemistry benchmark dataset or baseline report is present yet.
- PostgreSQL FTS uses the `simple` dictionary and OR-joined terms. A curated
  chemistry dictionary or `pg_trgm` fallback may improve recall for rare tokens.
- Index retention is manual or scheduled by an operator; it is not yet part of
  the API lifespan. Active, rebuilding, pending, and repair-required versions
  are protected.
- Chroma and BM25 modules remain as a rollback path only. They are not written
  during ingestion and should be removed after the rollback window closes.

## 10. Configuration reference

| Environment variable | Default | Purpose |
| --- | --- | --- |
| `DATABASE_URL` | `postgresql+psycopg://.../chem_process_studio` | Authoritative PostgreSQL + pgvector store |
| `EMBEDDING_PROVIDER` | `fastembed` | Embedding backend (`deterministic` in tests) |
| `EMBEDDING_MODEL` | `BAAI/bge-small-en-v1.5` | Dense embedding model |
| `EMBEDDING_MODEL_REVISION` | `bge-small-en-v1.5-v1` | Identity used to validate staged indexes |
| `EMBEDDING_DIMENSION` | `384` | Must match the `vector(384)` column |
| `RERANKER_MODEL` | `cross-encoder/ms-marco-MiniLM-L-6-v2` | Cross-encoder model |
| `ALLOW_LEGACY_PDF_CONTEXT` | `false` | Enable legacy filesystem paths in development |
| `PDF_CONTEXT_ALLOWED_ROOTS` | `.` | Allowed roots when legacy paths are enabled |
| `MAX_PDF_UPLOAD_BYTES` | `20971520` | Per-file upload limit |
| `MAX_DOCUMENTS_PER_USER` | `500` | Per-user document quota |
| `MAX_USER_STORAGE_BYTES` | `2147483648` | Per-user storage quota |
| `UPLOAD_RATE_LIMIT_PER_MINUTE` | `20` | Upload requests per IP per minute |
| `PREDICT_RATE_LIMIT_PER_MINUTE` | `60` | Prediction requests per IP per minute |
| `CLEANUP_WORKER_ENABLED` | `true` | Start the background cleanup loop with the API |
| `CLEANUP_WORKER_POLL_SECONDS` | `5` | Delay between worker polls |
| `CLEANUP_WORKER_BATCH_SIZE` | `10` | Jobs claimed per poll |
| `CLEANUP_WORKER_LEASE_SECONDS` | `300` | Crash-recovery lease for claimed jobs |
| `CLEANUP_MAX_RETRIES` | `10` | Cleanup attempts before a job is exhausted |
| `CLEANUP_RETRY_DELAY_SECONDS` | `60` | Base exponential retry delay |
| `CLEANUP_RETRY_MAX_DELAY_SECONDS` | `3600` | Maximum retry delay |
| `REDIS_URL` | empty | Enables shared rate limiting and login lockout |
| `RATE_LIMIT_BACKEND` | `auto` | `auto`, `memory`, or `redis` |
| `RATE_LIMIT_REDIS_FAILURE_MODE` | `fallback` | `fallback` or fail-closed `closed` |
| `INDEX_RETENTION_MIN_AGE_DAYS` | `7` | Minimum age before an inactive version is eligible |
| `INDEX_RETENTION_KEEP_VERSIONS` | `0` | Newest inactive versions always retained |
| `DB_POOL_SIZE` | `10` | PostgreSQL connection pool size |
| `LOG_FORMAT` | `json` | Structured or plain-text logs |

## 11. Source map

| Responsibility | Implementation |
| --- | --- |
| Retrieval agent and query | `agents/retriever.py` |
| Ingestion orchestration and hybrid fusion | `tools/retrieval/RAG_tool.py` |
| PDF identity and page metadata | `tools/retrieval/pdf_loader.py` |
| Page-aware chunking | `tools/retrieval/text_splitter.py` |
| Dense pgvector + sparse PostgreSQL FTS search | `database/retrieval_repository.py` |
| Manifests, verification, activation, orphan diagnostics | `database/index_store.py` |
| Versioned ingestion, repair, staged rebuilds | `services/pdf_inestion_services.py` |
| Embeddings and deterministic test provider | `services/embedding_service.py` |
| Fingerprints, chunk IDs, normalization | `services/indexing_config.py` |
| Retryable deletion cleanup | `services/document_cleanup_service.py` |
| Background worker and standalone runner | `services/cleanup_worker.py`, `scripts/run_cleanup_worker.py` |
| Distributed rate limiting/lockout | `middleware/rate_limit.py`, `middleware/rate_limit_store.py` |
| Index retention and report | `services/index_retention_service.py`, `scripts/run_index_retention.py` |
| Health, metrics, structured logging | `api/main.py`, `services/monitoring_service.py`, `middleware/logging.py`, `utils/metrics.py` |
| Upload/list/delete/reindex endpoints | `api/document_routes.py` |
| `/predict` authorization and document resolution | `api/routes.py` |
| Reranking | `tools/retrieval/reranker.py` |
| Offline metrics and strategy comparison | `tools/retrieval/evaluation.py`, `scripts/run_retrieval_evaluation.py` |
| Legacy rollback index code | `tools/retrieval/chroma_tool.py`, `tools/retrieval/bm25_tool.py` |
| Shared state contract | `utils/schema.py` and `graph/state.py` |
