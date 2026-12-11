

<div align="center">
  <img src="logo.png" alt="Chem Process Studio logo" width="80%" />
</div>

# ChenSTUDIO V2
### (Building a chemistry workflow with AI-assisted reaction prediction, retrieval, and explanation)
 
Chem Process Studio is an experimental AI-assisted chemistry workflow for reaction prediction, document-grounded retrieval, and explanation generation. The repository combines chemistry tooling, retrieval-augmented generation, and a supervisor-style orchestration layer around a shared workflow state.

> Status: the core multi-agent workflow and the PostgreSQL/pgvector document architecture are implemented. The `/predict` API accepts reaction data plus either database document UUIDs (`document_ids`) or, when explicitly enabled for development, legacy PDF paths. PDFs uploaded through `/documents/upload` are chunked and indexed in the authenticated user's PostgreSQL namespace. The backend now includes a crash-safe cleanup worker, shared Redis rate limiting and login lockout, operational health/metrics endpoints, index-retention tooling, and reproducible retrieval evaluation. The predictor/runtime integrations, production document lifecycle UI, and full deployment automation are still in progress.
>
> **Recent Fixes (Sept 2026):** Canonical SMILES reactant order bug fixed (preserves original order for prediction), LLM error handling with fallbacks, retry middleware refinements, intent classification parsing improved. See [UPGRADES_AND_ARCHITECTURE.md](UPGRADES_AND_ARCHITECTURE.md) for details.

Retrieval V2 is documented in [V2_retriever.md](V2.source_documentation/V2_retriever.md). Documents, chunks, page text, manifests, and embeddings are now stored in PostgreSQL with pgvector; dense pgvector search and PostgreSQL full-text search are fused with reciprocal-rank fusion, then reranked with a cross-encoder.

---

## What this project is trying to do

The project aims to support a chemistry workflow where a user provides a reaction input such as a SMILES string and reaction conditions, and the system can:

- validate the input molecule,
- optionally retrieve supporting literature from uploaded PDFs,
- generate a predicted reaction outcome and mechanism,
- verify the output against chemistry rules and retrieved context,
- produce a readable explanation report,
- and optionally pause for human review when confidence or validation quality is low.

The repository is organized around a multi-agent pattern in which each agent handles one responsibility and a supervisor coordinates them.

---

## High-level pipeline

The current workflow is structured as follows:

1. User input is collected
   - The system expects a reaction input such as a SMILES string and a dictionary of reaction conditions.
   - The shared workflow state is defined in the schema layer and is passed between agents.

2. Supervisor plans the workflow
   - The supervisor agent inspects the requested intent and decides which agents need to run.
   - Supported intents include prediction, validation, and explanation.
   - The supervisor uses an agent registry to resolve which callable agent should run and what middleware should be applied.

3. Validator agent runs first for prediction workflows
   - The validator checks the input SMILES with RDKit.
   - It canonicalizes the molecule when possible and returns validation warnings/errors.
   - The resulting canonical SMILES is stored in the workflow state.

4. Retriever agent checks for supporting context
  - If documents were successfully ingested, the retriever builds one chemistry-aware query from the canonical SMILES, mechanism, and reaction conditions.
  - It searches the user's pgvector embeddings and PostgreSQL full-text index, combines rankings with reciprocal-rank fusion, and reranks the candidates with a cross-encoder.
  - Retrieval is scoped to the authenticated user and to authorized database document UUIDs. Checksums are response metadata only and never used as authorization keys.

5. Pre-review step can interrupt before prediction
   - A pre-review human review payload can be created before the predictor runs.
   - This allows the user to review the input payload and approve, modify, or reject it before prediction begins.

6. Predictor agent generates the reaction prediction
   - The predictor wraps the reaction prediction logic in a dedicated tool class.
   - It preprocesses the state, builds a prediction prompt, calls the prediction logic, and formats the result.
   - The output includes the predicted reaction, confidence score, mechanism, and metadata.

7. Verifier agent evaluates the predicted result
   - The verifier checks whether the predicted product is valid with RDKit.
   - It also scores how well the predicted mechanism and context align with the retrieved evidence.
   - The verification output is stored as validation results and validation scores.

8. Retry and human-review middleware can change the path
   - If validation fails, the supervisor may retry from the predictor or retriever stage.
   - If confidence is low or validation remains weak after retries, the workflow can trigger a human review step.

9. Explainer agent produces the final narrative report
   - The explainer takes the state and converts it into a concise human-readable report.
   - It does not invent new facts; it simply transforms the already-generated state into a clear summary.

---

## Supervisor agent overview

The supervisor is the orchestration layer of the project. Its responsibilities include:

- receiving the current workflow state and an intent,
- selecting the next agent to run based on the workflow plan,
- executing the agent call,
- applying any required middleware before and after the agent step,
- handling retry logic when validation fails,
- and triggering a human review path when the workflow requires human approval or correction.

The supervisor currently exposes the following logical operations:

- `plan(intent)`: chooses a staged workflow for prediction, validation, or explanation.
- `invoke(state, agent_name)`: resolves an agent from the registry and runs it with middleware.
- `execute_workflow(state, workflow)`: runs a sequence of agents in order.
- `handle_middleware(state, middleware_name, middleware_result)`: routes retry or review decisions.

In practice, the supervisor is the central coordinator that connects the validator, retriever, predictor, verifier, explainer, and human-review components.

---

## Main project structure

```text
Chem_Procress_studio/
├── agents/
│   ├── explainer.py          # Produces the final explanation report.
│   ├── predictor.py         # Calls the reaction prediction workflow.
│   ├── pre_review.py        # Pre-prediction human review wrapper.
│   ├── retriever.py        # Uses uploaded literature context for retrieval.
│   ├── supervisor.py       # Main orchestration layer.
│   ├── validator.py        # Validates and canonicalizes SMILES.
│   └── verifier.py         # Checks predictions against context/mechanism rules.
├── api/
│   ├── main.py             # FastAPI application entrypoint and health route.
│   ├── routes.py           # /predict, authorization, legacy-path gate, audit logs.
│   ├── document_routes.py  # Upload/list/detail/chunks/delete/reindex endpoints.
│   └── auth_routes.py      # Registration, login, API keys, account deactivation.
├── database/
│   ├── chem_process_studio_schema.sql   # Reference DDL (pgvector extension required)
│   ├── DATABASE_DESIGN.md               # Full database design document
│   ├── database.py                       # Async SQLAlchemy engine/session and init_db
│   ├── models.py                         # ORM models, manifests, cleanup jobs
│   ├── service.py                        # Document lifecycle and audit operations
│   ├── index_store.py                    # Manifests, chunks, embeddings, activation, orphans
│   ├── retrieval_repository.py           # User-scoped pgvector + PostgreSQL FTS search
│   ├── schema_migrations.py              # Idempotent additive migration phases
│   ├── test_database.py                  # Database unit tests
│   ├── docker-compose.yml                # PostgreSQL + pgvector
│   ├── chroma/                           # Legacy rollback data only.
│   └── Untitled Diagram.drawio           # ER diagram (draw.io)
├── graph/
│   └── state.py            # Shared workflow state definition.
├── middleware/
│   ├── guardrails.py       # Guardrails scaffolding.
│   ├── interrupts.py       # Interrupt-related helpers.
│   ├── limits.py           # Tool/model rate-limit middleware.
│   ├── logging.py          # Logging scaffolding.
│   ├── rate_limit.py       # Per-IP request limits and login lockout.
│   ├── timeout.py          # Request timeout wrapper.
│   └── retry.py            # Retry decision middleware.
├── prompts/
│   ├── explainer_prompt.py
│   ├── prediction_prompt.py
│   ├── Retriever_prompt.py
│   ├── Validator_prompt.py
│   └── verifier_prompt.py
├── services/
│   ├── pdf_inestion_services.py   # Versioned ingestion, repair, and staged rebuilds.
│   ├── embedding_service.py       # FastEmbed and deterministic test embeddings.
│   ├── indexing_config.py         # Fingerprints, chunk IDs, normalization.
│   └── document_cleanup_service.py # Retryable, user-scoped deletion cleanup.
├── skills/
│   ├── explain.md
│   ├── literature_search.md
│   ├── predict.md
│   ├── report.md
│   └── Validate.md
├── tools/
│   ├── chemistry/
│   │   └── RDKit_tool.py    # SMILES validation and chemistry utility logic.
│   ├── prediction/
│   │   └── Rxn_predict_tool.py
│   ├── retrieval/
│   │   ├── bm25_tool.py      # Legacy rollback only; not written during ingestion.
│   │   ├── chroma_tool.py    # Legacy rollback only; not written during ingestion.
│   │   ├── evaluation.py     # Offline retrieval and groundedness metrics.
│   │   ├── pdf_loader.py     # PDF loading and checksum identity.
│   │   ├── RAG_tool.py       # Ingestion, pgvector/FTS retrieval, and RRF fusion.
│   │   ├── reranker.py       # Lazy cross-encoder reranking.
│   │   └── text_splitter.py  # Page-aware chunking.
│   └── verification/
│       ├── Context_verifier.py
│       └── mechaism_verifier.py
├── utils/
│   ├── agent_registry.py   # Central registry of agent callables and middleware.
│   ├── llm.py              # LLM wrapper helpers.
│   └── schema.py           # Typed workflow state definition.
├── docker-compose.yml
├── requirements.txt
└── Readme.MD
```

---

## Component responsibilities

### 1. Agents

- Validator agent
  - Validates the input SMILES string.
  - Canonicalizes it with RDKit.
  - Returns warnings and errors in the state.

- Retriever agent
  - Looks for supporting context from uploaded PDFs.
  - Uses PostgreSQL full-text search plus pgvector cosine search, scoped to the authenticated user.
  - Returns retrieved document chunks with metadata.

- Pre-review agent
  - Creates a payload for human review before the predictor runs.
  - Lets the user approve or modify the planned prediction input.

- Predictor agent
  - Forms the core reaction prediction step.
  - Uses the predictor tool class to preprocess, build prompts, and produce output.

- Verifier agent
  - Checks the predicted output for validity and consistency.
  - Combines RDKit-based validation with context and mechanism scoring.

- Explainer agent
  - Converts the workflow state into a readable explanation report.

- Supervisor agent
  - Orchestrates the whole workflow and manages middleware-driven retries and review.

### 2. Tools

- RDKit tool
  - Performs molecular validation and canonicalization.
  - Checks basic chemistry constraints and structural sanity.

- Prediction tool
  - Encapsulates the reaction prediction lifecycle.
  - Currently uses a placeholder model call and formatting flow.

- Retrieval tools
  - Load PDFs, split them into page-aware chunks, and persist pages, chunks, manifests, and embeddings in PostgreSQL.
  - Retrieve relevant context with pgvector dense search, PostgreSQL full-text search, RRF fusion, and cross-encoder reranking.
  - Chroma and the JSON BM25 index remain only as a rollback path and are no longer written during ingestion.

- Verification tools
  - Score the quality of retrieved context and chemistry mechanism alignment.

### 3. Middleware and control flow

- Retry middleware
  - Decides whether to retry from the predictor or retriever stage based on validation failures.

- Post-review middleware
  - Decides whether a human review interruption is needed after prediction and verification.

- Limits middleware
  - Helps cap tool or model usage in the workflow.

---

## Shared workflow state

The workflow relies on a typed state object defined in the schema layer. This state carries:

- the user input and task type,
- SMILES and canonical SMILES,
- reaction conditions,
- uploaded and ingested documents,
- retrieved context chunks,
- prediction output and confidence,
- verification results and scores,
- human feedback,
- explanation report,
- warnings,
- retry counts,
- current workflow status,
- and current active agent.

This state is the backbone of the system and is passed from one agent to the next.

---

## Retrieval V2 and document ingestion flow

The retrieval pipeline is built around these steps:

1. A PDF is validated, assigned a SHA-256 document identity, and stored below the authenticated user's upload namespace.
2. Pages are split into 1,200-character chunks with 150-character overlap while preserving page metadata.
3. Deterministic chunk IDs include the user, document UUID, indexing version, chunk position, and content hash, so two users can never share chunk identities.
4. Pages, chunks, manifests, and 384-dimensional embeddings are persisted in PostgreSQL. Dense search uses pgvector cosine distance; sparse search uses PostgreSQL full-text ranking.
5. A query is built from the canonical reaction, mechanism, and sorted conditions.
6. Dense and sparse candidates are fused with reciprocal-rank fusion.
7. Up to 30 fused candidates are reranked with a lazy cross-encoder; up to 8 cited chunks are placed in workflow state.
8. If the reranker is unavailable, the top fused candidates are returned with a warning.

### Authoritative document architecture (PostgreSQL + pgvector)

| Concern | Implementation |
| --- | --- |
| Document ownership | Every document, page, chunk, embedding, and manifest row carries `user_id`; composite foreign keys enforce `(document_id, user_id)` consistency. |
| Duplicate detection | Partial unique index `uq_documents_user_checksum_active` on `(user_id, checksum_sha256) WHERE deleted_at IS NULL`. Identical PDFs uploaded by different users are stored independently. |
| Index versioning | `index_manifests` records the fingerprint, embedding identity, expected chunk count, and status for each `indexing_version`. |
| Staged rebuilds | A new version is written under a new manifest while the old version remains active. Activation only happens after verification that every expected embedding exists and matches the active model/revision/dimension. |
| Repair | Manifest chunk rows let the ingestion path regenerate missing embeddings directly from stored chunks, without reopening or re-parsing the PDF. |
| Retrieval isolation | `user_id` and authorized database document UUIDs are applied inside SQL. Invalid or foreign document UUIDs fail closed, and no cross-user vectors are ranked. |
| Deletion | Deletion is soft first (`deletion_pending`), excludes the document from retrieval immediately, and queues a retryable `cleanup_jobs` task. Cleanup removes embeddings, chunks, pages, manifests, and the user-owned file, then marks the document `deleted`. |
| Cleanup worker | Background worker polls due jobs, claims them atomically with `FOR UPDATE SKIP LOCKED`, renews leases while working, recovers expired leases, and applies capped exponential backoff. It runs in API processes by default or standalone via `scripts/run_cleanup_worker.py`. |
| Shared limits | Upload/predict limits and login lockout use Redis sorted sets plus Lua when `REDIS_URL` is configured, so all API workers share state. Redis failure is fail-open to local enforcement (`fallback`) or fail-closed 503 (`closed`). |
| Observability | JSON/plain structured logs include a request ID, access logs, API/worker/database/embedding/retrieval metrics, and additive health endpoints for database, worker, embedding, storage, rate limiting, and metrics. |
| Index retention | Inactive versions are reported before deletion and removed only when old enough, outside the keep window, not active/rebuilding/pending/repair-required. Active retrieval is never affected. |
| Legacy PDF paths | `pdf_context` is disabled by default (`ALLOW_LEGACY_PDF_CONTEXT=false`). When enabled for development, paths are restricted to configured roots. New clients use `POST /documents/upload` and `document_ids`. |

### Document API surface

- `POST /documents/upload` — validate, store, chunk, embed, and index one PDF.
- `GET /documents` — paginated, user-scoped document listing.
- `GET /documents/{document_id}` — user-scoped document detail.
- `GET /documents/{document_id}/chunks` — paginated chunk retrieval with page citations.
- `DELETE /documents/{document_id}` — schedule soft deletion and cleanup.
- `POST /documents/{document_id}/reindex` — repair or stage a rebuild for a stored document.

Upload quotas, per-IP rate limits, request timeouts, prediction concurrency limits, secure error messages, and audit logs are enforced at the API layer.

Operational endpoints (additive; `/health` keeps its original response shape):

- `GET /health/live` — cheap liveness probe.
- `GET /health/db` — PostgreSQL connectivity, pgvector version, `vector(384)` column, HNSW index, and required tables.
- `GET /health/worker` — cleanup worker state, timestamps, counters, and last error type.
- `GET /health/embedding` — embedding provider/model/dimension status.
- `GET /health/storage` — upload-directory availability and usage.
- `GET /health/rate-limit` — selected limiter backend and Redis reachability.
- `GET /health/metrics` — process-local counters and latency summaries.

### Production operations

Run the cleanup worker inside API processes (`CLEANUP_WORKER_ENABLED=true`) or
as a dedicated service:

```bash
python scripts/run_cleanup_worker.py
python scripts/run_cleanup_worker.py --once
```

Report obsolete index versions before deleting anything:

```bash
python scripts/run_index_retention.py --user-id <uuid>
python scripts/run_index_retention.py --user-id <uuid> --apply --yes
```

The first command is always a dry run. Deletion is batched, transactional per
version, audited, and protected against active, rebuilding, pending, and
repair-required versions.

Compare retrieval strategies on a labeled fixture without re-ingesting PDFs or
regenerating embeddings:

```bash
python scripts/run_retrieval_evaluation.py \
  --fixture evaluation_cases.json \
  --strategy dense sparse hybrid hybrid_rerank \
  --k 5 10 \
  --output retrieval_report.json
```

For multiple API workers, point every process at the same `REDIS_URL`. Keep
`RATE_LIMIT_REDIS_FAILURE_MODE=fallback` for local enforcement during an outage,
or use `closed` when protected routes must fail closed. Probe `/health/worker`,
`/health/db`, `/health/embedding`, `/health/storage`, `/health/rate-limit`, and
`/health/metrics` from the platform health checker.

### Migration, deployment, and rollback

- Alembic revision: `alembic/versions/0001_document_pgvector.py`.
- The same idempotent migration phases run from `database.database.init_db()`.
- Before upgrading, back up PostgreSQL. The development backup used during this migration is outside the repository.
- Verify a clean deployment with `alembic upgrade head && alembic check`.
- Databases created by an older `init_db()` may already contain the idempotent schema but have no `alembic_version` row. Run `alembic upgrade head` (idempotent), or after confirming the schema matches, record the baseline with `alembic stamp head`; do not let Alembic attempt a downgrade.
- Apply the migration, deploy the new application, then verify document counts, embedding counts, manifest status, and retrieval isolation before closing the rollback window.
- **Rollback:** the Alembic downgrade is intentionally disabled because dropping vector columns and document tables is irreversible. To roll back, restore the pre-migration PostgreSQL backup and redeploy the previous application version. Chroma/BM25 packages and legacy fields remain in the repository only for this rollback window.

This gives the predictor and verifier access to literature-based context.

---

## Current implementation status

| Area | Status |
| --- | --- |
| SMILES validation | Implemented |
| Molecule canonicalization | Implemented |
| PDF loading | Implemented |
| PDF chunking | Implemented |
| PostgreSQL + pgvector retrieval | Implemented |
| Versioned index manifests and repair | Implemented |
| Soft deletion and retryable cleanup | Implemented |
| Background cleanup worker and health | Implemented |
| Shared rate limiting and login lockout | Implemented (Redis; local fallback) |
| Structured logging, metrics, and dependency health | Implemented |
| Index-version retention | Implemented (operator-run, dry-run first) |
| Validation agent | Implemented |
| Retriever agent | Implemented |
| Predictor agent | Implemented with Modal API integration (original reactant order preserved) |
| Verifier agent | Implemented with scoring-based validation + LLM fallbacks |
| Explainer agent | Implemented with fallback template |
| Supervisor orchestration | Implemented as a central planner/executor |
| Human review flow | Implemented as a review interrupt pattern |
| API server | `/predict`, authentication, document lifecycle, and operational health endpoints implemented |
| Persistent database integration | **Implemented** (PostgreSQL + pgvector + SQLAlchemy + async) |
| Full end-to-end UI | Streamlit test UI implemented |
| Retrieval V2 | Implemented: pgvector + PostgreSQL FTS + RRF + cross-encoder fallback |
| Retrieval evaluation | Precision/Recall@K, MRR, nDCG@K, latency, and strategy comparison implemented; labeled benchmark pending |
| LLM error handling | Fallback scores/reports for credit-limited scenarios |

---

## Setup

### Prerequisites

- Python 3.10+
- Docker & Docker Desktop (PostgreSQL with the pgvector extension; Redis for optional caching)
- A working LLM provider configuration for the wrappers in the project
- The embedding model is downloaded by FastEmbed on first use (or use `EMBEDDING_PROVIDER=deterministic` in tests)

### Install dependencies

```bash
python -m venv .venv
source .venv/bin/activate
# On Windows:
# .venv\Scripts\activate
pip install -r requirements.txt
```

### Database Setup (PostgreSQL + pgvector)

The primary document and application store is PostgreSQL with the pgvector
extension:

| Database | Purpose | Container |
|----------|---------|-----------|
| **PostgreSQL + pgvector** | Users, documents, pages, chunks, embeddings, manifests, workflows, predictions | `chem-studio-postgres` |
| **Redis** | Shared rate limiting and login lockout across API workers | `chem-studio-redis` |

Start PostgreSQL and Redis:

```bash
cd database
docker compose up -d
```

This creates:
- Database: `chem_process_studio`
- User: `chemstudio`
- Password: `chemstudio_dev` (or set `POSTGRES_PASSWORD` in `.env`)
- PostgreSQL port: 5432
- Redis port: 6379

The `pgvector/pgvector:pg15` image preinstalls the extension. `init_db()` runs
`CREATE EXTENSION IF NOT EXISTS vector` before creating tables.

### Database Schema

The schema is defined in:
- `database/chem_process_studio_schema.sql` — Reference DDL generated from the ORM
- `database/models.py` — SQLAlchemy ORM models
- `alembic/versions/0001_document_pgvector.py` — Alembic migration

Key tables:
- `users`, `api_keys` — Authentication
- `documents`, `document_pages`, `document_chunks`, `document_embeddings` — PDF ingestion and pgvector search
- `index_manifests`, `index_manifest_chunks` — Versioned indexing and repair
- `cleanup_jobs` — Retryable soft-deletion cleanup
- `workflow_runs`, `workflow_steps` — Workflow persistence & resume
- `predictions` — Prediction history
- `human_reviews` — Human-in-the-loop audit trail
- `audit_logs` — Immutable action log

### Run Database Tests

```bash
cd D:\Chem_Procress_studio
pytest database/test_database.py -v
```

Tests verify: connection, CRUD operations, foreign keys, JSONB fields, constraints.

### Environment Variables

Create a `.env` file in the project root:

```env
# Database
DATABASE_URL=postgresql+psycopg://chemstudio:chemstudio_dev@localhost:5432/chem_process_studio
TEST_DATABASE_URL=postgresql+psycopg://chemstudio:chemstudio_dev@localhost:5432/chem_process_studio_test

# Embeddings
EMBEDDING_PROVIDER=fastembed
EMBEDDING_MODEL=BAAI/bge-small-en-v1.5
EMBEDDING_MODEL_REVISION=bge-small-en-v1.5-v1
EMBEDDING_DIMENSION=384

# Shared rate limiting and login lockout
REDIS_URL=redis://localhost:6379/0
RATE_LIMIT_BACKEND=auto
RATE_LIMIT_REDIS_FAILURE_MODE=fallback

# Cleanup worker (defaults shown)
CLEANUP_WORKER_ENABLED=true
CLEANUP_WORKER_POLL_SECONDS=5
CLEANUP_WORKER_BATCH_SIZE=10
CLEANUP_WORKER_LEASE_SECONDS=300
CLEANUP_MAX_RETRIES=10
CLEANUP_RETRY_DELAY_SECONDS=60
CLEANUP_RETRY_MAX_DELAY_SECONDS=3600

# Connection pool and observability
DB_POOL_SIZE=10
DB_MAX_OVERFLOW=20
LOG_FORMAT=json
LOG_LEVEL=INFO

# Index retention (operator-run; dry-run by default)
INDEX_RETENTION_MIN_AGE_DAYS=7
INDEX_RETENTION_KEEP_VERSIONS=0

# LLM providers
OPENAI_API_KEY=your_key_here
GOOGLE_API_KEY=your_key_here

# Document lifecycle limits (defaults shown)
ALLOW_LEGACY_PDF_CONTEXT=false
MAX_DOCUMENTS_PER_USER=500
MAX_USER_STORAGE_BYTES=2147483648
UPLOAD_RATE_LIMIT_PER_MINUTE=20
PREDICT_RATE_LIMIT_PER_MINUTE=60
```

See `.env.example` for all options.

---

## Important implementation notes

- The prediction pipeline integrates with a deployed Modal API (`MODEL_ENDPOINT`); the tool encapsulates payload building, retries, and postprocessing.
- **Fixed:** Canonical SMILES reorders reactants alphabetically; the predictor now sends `original_smiles` (user input order) to the model while keeping canonical SMILES for validation.
- New clients upload multipart PDFs through `POST /documents/upload`, then reference the returned `db_document_id` in `document_ids`. Legacy `pdf_context` paths are disabled in production.
- PostgreSQL full-text search replaced the JSON BM25 index; Chroma and BM25 code remain only for the rollback window and are not written during ingestion.
- The cross-encoder reranker is lazy-loaded and falls back to RRF results if its model is unavailable.
- **Added:** PostgreSQL/pgvector document architecture with user isolation, versioned manifests, embedding repair, retryable deletion cleanup, upload quotas, rate limits, audit logs, and test coverage for isolation, duplicates, indexing, deletion, and retrieval.
- The supervisor is the main integration point for workflow control, retries, and human review.
- Authentication, per-user document isolation, durable document lifecycle APIs, request safeguards, a crash-safe cleanup worker, shared Redis rate limiting, structured logging, health/metrics endpoints, and index retention are implemented. Remaining production work is mainly deployment automation, alerting/dashboards, and a reviewed retrieval benchmark.
- See `docs/production_readiness/IMPLEMENTATION_REPORT.md` for verification commands, measured results, and known limitations.
- The project is a strong foundation for a research-oriented chemistry assistant, but it still needs more integration work to become a complete application.

---

## Recommended next steps

- Build and review a labeled chemistry retrieval benchmark, then record Precision@K, Recall@K, MRR, nDCG@K, and latency baselines for dense, sparse, hybrid, and reranked retrieval.
- Add alerting and dashboards for retry-exhausted cleanup jobs, stale workers, manifest `repair_required` states, Redis outages, and storage growth.
- Replace the Modal prediction model with a higher-quality reaction prediction model or service.
- Expand the verifier logic and make the confidence thresholds more domain-specific.
- Add deployment automation for migrations, the dedicated worker process, Redis, and scheduled retention.
- Remove the Chroma/BM25 rollback code after the rollback window closes.
- Add authentication (API keys, JWT) and tenant isolation — **schema ready** (`users`, `api_keys` tables).
- Add observability (LangSmith tracing, Prometheus metrics, structured logging).
- Wire the pre-review human-in-the-loop step into the default prediction workflow.
- Improve the Streamlit UI with conversation history, document management, and visualization.
