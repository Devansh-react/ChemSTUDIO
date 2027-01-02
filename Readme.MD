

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
- and provide a pre-review interrupt capability plus post-review recommendation warnings for human oversight.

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
   - The pre-review agent creates a review payload before the predictor runs.
   - Interactive graph calls can interrupt here; the `/predict` API auto-approves. Current code records a resumed decision but does not apply modifications or route a rejection.

6. Predictor agent generates the reaction prediction
   - The predictor wraps the reaction prediction logic in a dedicated tool class.
   - It preprocesses the state, builds a prediction prompt, calls the prediction logic, and formats the result.
   - The output includes the predicted reaction, confidence score, mechanism, and metadata.

7. Verifier agent evaluates the predicted result
   - The verifier checks whether the predicted product is valid with RDKit.
   - Retrieved-context checks are advisory when a mechanism is supplied; the
     removed LLM mechanism verifier is not called or scored.
   - The verification output stores structural product validation, optional
     context evidence, and an explicit chemical-correctness uncertainty note.

8. Retry and post-review middleware can change the path
   - Product validation failures or low confidence can retry from the
     predictor; weak retrieved-context validation can retry from the retriever.
   - When its post-review predicates are met, middleware adds a human-review recommendation warning. It does not currently invoke the registered `human_review` agent.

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
- handling predictor or retriever retries when verification fails,
- and recording post-review recommendations as warnings.

The supervisor currently exposes these operations:

- `plan(intent)`: chooses a staged workflow for prediction, validation, or explanation.
- `run(state)`: initializes the workflow plan, invokes the compiled LangGraph, and persists run status.
- `_create_agent_node(...)`: wraps each registered agent with middleware and workflow-step persistence.
- `handle_middleware(state, middleware_name, middleware_result)`: routes retry or review decisions.

In practice, the supervisor connects the validator, retriever, pre-review, predictor, verifier, and explainer. The `human_review` agent is registered but is not included in the standard workflow plan.

---

## End-to-end architecture and execution diagrams

These diagrams follow the current code paths. The top-level API currently exposes prediction, authentication, document lifecycle, and health routes; validation-only and explanation-only plans are supported by the supervisor but do not have dedicated HTTP endpoints.

### Runtime architecture

```mermaid
flowchart LR
    Client["Streamlit UI or REST client"] -->|HTTP + X-API-Key| ASGI["FastAPI application"]

    subgraph Edge["Request boundary"]
        ASGI --> Context["Request ID, access log, API metrics"]
        Context --> Timeout["Request timeout"]
        Timeout --> CORS["CORS"]
        CORS --> Dispatch{"Route"}
    end

    Dispatch --> AuthAPI["/auth/*"]
    Dispatch --> DocAPI["/documents/*"]
    Dispatch --> PredictAPI["POST /predict"]
    Dispatch --> HealthAPI["/health/*"]

    AuthAPI --> Auth["API-key auth, scopes, account and key lifecycle"]
    DocAPI --> DocFlow["Upload, list, inspect, chunks, reindex, delete"]
    PredictAPI --> PredictGuard["Auth scope + rate limit + document authorization"]
    PredictGuard --> State["ReactionState"]
    State --> Supervisor["SupervisorAgent"]

    subgraph Graph["LangGraph orchestration"]
        Supervisor --> Planner["Intent planner / router"]
        Planner --> Registry["AGENT_REGISTRY"]
        Registry --> WrappedNodes["Agent node + middleware wrapper"]
        WrappedNodes --> Middleware["Per-agent middleware: tool_limit before validator/retriever;<br/>model_limit before predictor/explainer;<br/>retry + post_review after verifier"]
        Middleware --> Validator["validator"]
        Middleware --> Retriever["retriever"]
        Middleware --> PreReview["pre_review"]
        Middleware --> Predictor["predictor"]
        Middleware --> Verifier["verifier"]
        Middleware --> Explainer["explainer"]
        WrappedNodes -. registry entry, not in standard plan .-> HumanReview["human_review"]
        Validator --> Supervisor
        Retriever --> Supervisor
        PreReview --> Supervisor
        Predictor --> Supervisor
        Verifier --> Supervisor
        Explainer --> Supervisor
    end

    Middleware -. current tool/model limits return allowed=true .-> LimitNote["No active token/call cap in these middleware functions"]
    PreReview --> ReviewHelper["human_review_agent interrupt helper"]
    Validator --> RDKit["RDKit validation / canonicalization"]
    Retriever --> Retrieval["Hybrid retrieval"]
    Retrieval --> Dense["pgvector cosine search"]
    Retrieval --> Sparse["PostgreSQL full-text search"]
    Dense --> RRF["Reciprocal-rank fusion"]
    Sparse --> RRF
    RRF --> Reranker["Cross-encoder reranker"]
    Predictor --> ModelAPI["ReactionPredictor + reagent_resolver"]
    ModelAPI --> RemoteModel["Configured MODEL_ENDPOINT /predict"]
    Predictor -. rejected remote product or fallback path .-> LLM["Configured LLM"]
    Verifier --> ChemCheck["RDKit product + reaction checks"]
    Verifier --> ContextCheck["Context verifier"]
    Explainer --> LLM

    Auth --> Postgres[("PostgreSQL + pgvector<br/>users / api_keys / documents / pages / chunks / embeddings / manifests<br/>cleanup_jobs / workflow_runs / workflow_steps / predictions / audit_logs")]
    DocFlow --> Ingestion["PDF ingestion / versioned indexing"]
    Ingestion --> Postgres
    Retrieval --> Postgres
    Supervisor --> RunStore["Workflow runs, steps, predictions"]
    RunStore --> Postgres

    AuthAPI --> RateLimit["Rate-limit store"]
    DocAPI --> RateLimit
    PredictAPI --> RateLimit
    RateLimit --> Redis[("Redis, when configured")]
    RateLimit -. no Redis configured or fallback mode .-> MemoryLimit["In-process memory limiter"]

    HealthAPI --> HealthChecks["DB, model, worker, embedding, storage, limiter, metrics"]
    ASGI -. lifespan starts/stops .-> Worker["CleanupWorker"]
    Worker --> CleanupService["Claim due jobs, lease, retry, cleanup"]
    CleanupService --> Postgres
    CleanupService --> Files["User-scoped PDF storage"]
    PredictAPI --> Response["PredictionResponse + warnings + metadata"]
```

### Supervisor plans, shared state, and retry scenarios

```mermaid
flowchart TD
    Start["Request or direct SupervisorAgent.run(state)"] --> Init["status=initialized; set current_agent=supervisor"]
    Init --> Intent{"task_type supplied?"}
    Intent -->|prediction / validation / explanation| Plan
    Intent -->|otherwise| Classify["classify_intent: query contains explain/why → explanation;<br/>valid/check → validation; otherwise → prediction"]
    Classify --> Plan["plan(intent)"]

    Plan -->|prediction| PlanPred["validator → retriever → pre_review → predictor → verifier → explainer"]
    Plan -->|validation| PlanValidate["validator"]
    Plan -->|explanation| PlanExplain["explainer"]
    PlanPred --> RunRecordPred["Create workflow_run when user_id and DB are available"]
    PlanValidate --> RunRecordVal["Create workflow_run when user_id and DB are available"]
    PlanExplain --> RunRecordExplain["Create workflow_run when user_id and DB are available"]
    RunRecordPred --> V["validator: RDKit validate SMILES, set canonical_smiles;<br/>status=validated or failed"]
    V --> VOk{"Input valid?"}
    VOk -->|no| Failed["status=failed → END"]
    VOk -->|yes| R["retriever agent"]

    R --> HasDocs{"pdf_ingested?"}
    HasDocs -->|no| EmptyContext["No search; retrieved_context=[];<br/>external_doc_available=false"]
    HasDocs -->|yes| AuthScope{"user_id present?"}
    AuthScope -->|no| RetrievalWarning["No retrieval; add authenticated-user warning"]
    AuthScope -->|yes| Query["Build query from canonical SMILES,<br/>mechanism, sorted conditions"]
    Query --> Hybrid["Dense pgvector + sparse PostgreSQL FTS;<br/>both user/document scoped"]
    Hybrid --> Fuse["Fuse up to 40 dense + 40 sparse candidates;<br/>RRF returns up to 30"]
    Fuse --> Candidates{"Candidates found?"}
    Candidates -->|no| NoMatches["Empty context + no-relevant-chunks warning"]
    Candidates -->|yes| Rerank["Cross-encoder reranks; keep up to 8 cited chunks"]
    Rerank --> RerankOK{"Reranker available?"}
    RerankOK -->|no| RRFallback["Use top RRF chunks + warning"]
    RerankOK -->|yes| ContextReady["Store reranked cited context"]
    EmptyContext --> Pre
    RetrievalWarning --> Pre
    NoMatches --> Pre
    RRFallback --> Pre
    ContextReady --> Pre

    Pre["pre_review: construct review payload;<br/>status=pre_reviewed"] --> APIReview{"skip_human_review=true?"}
    APIReview -->|yes, normal /predict API| AutoApprove["Auto-approve; continue"]
    APIReview -->|no, interactive graph call| Interrupt["LangGraph interrupt(payload); checkpointed graph awaits resume"]
    Interrupt --> Feedback["On resume, record feedback decision/comment/edited_fields"]
    AutoApprove --> Model
    Feedback --> Model

    Model["predictor: require canonical SMILES + mechanism"]
    Model --> ReagentResolve["ReactionPredictor + reagent_resolver:<br/>preserve original reactant order; resolve reagent SMILES<br/>from built-in map or optional PubChem lookup"]
    ReagentResolve --> RemoteCall["POST configured MODEL_ENDPOINT /predict;<br/>HTTP retries + timeout"]
    RemoteCall --> RemoteOK{"Remote request succeeded?"}
    RemoteOK -->|no| PredictFail["Set status=failed + sanitized warning"]
    RemoteOK -->|yes| RemoteProduct{"Remote product passes reaction checks?"}
    RemoteProduct -->|yes| Prediction["Store prediction, confidence, mechanism, metadata;<br/>status=predicted"]
    RemoteProduct -->|no| LLMFallback["Try LLM fallback unless disabled;<br/>candidate must pass SMILES + reaction guards"]
    LLMFallback --> FallbackOK{"Valid fallback product?"}
    FallbackOK -->|yes| Prediction
    FallbackOK -->|no| RemoteRejected["Keep remote result (if any), record fallback failure;<br/>status=predicted with warning"]
    Prediction --> Verify
    RemoteRejected --> Verify
    PredictFail --> Failed

    Verify["verifier: RDKit product/reaction validation +<br/>context score (pass ≥ 0.25) + mechanism score (pass ≥ 0.50);<br/>status=verified"]
    Verify --> RetryDecision{"Retry middleware decision"}
    RetryDecision -->|no validation results| UnsupportedRetry["Middleware targets validator, but supervisor retry handler<br/>does not support that target"]
    UnsupportedRetry --> RetryError["Supervisor catches workflow exception;<br/>status=failed → END"]
    RetryError --> Failed
    RetryDecision -->|product or mechanism invalid;<br/>predictor retry count below 3| RetryPredict["retry_count[predictor]++, workflow++;<br/>plan = predictor → verifier → explainer"]
    RetryDecision -->|context validation false;<br/>retriever retry count below 2| RetryRetriever["retry_count[retriever]++, workflow++;<br/>plan = retriever → pre_review → predictor → verifier → explainer"]
    RetryDecision -->|confidence below 0.50 and predictor retry count below 3| RetryPredict
    RetryDecision -->|no retry, or workflow retries reached 5| ReviewCheck
    RetryPredict -->|resume predictor plan| Model
    RetryRetriever -->|resume retriever plan| R

    ReviewCheck{"Post-review predicate met?"}
    ReviewCheck -->|product invalid or confidence below 0.60 after 3 predictor retries;<br/>or mechanism below 0.20 / context below 0.35 after 2 verifier retries| Warning["Append human-review-recommended warning;<br/>does not invoke human_review agent"]
    ReviewCheck -->|no| Explain
    Warning --> Explain
    Explain["explainer: LLM report, template fallback on error;<br/>status=explained"]
    Explain --> Complete["Supervisor marks plan complete;<br/>status=completed → END"]

    RunRecordVal --> ValidateOnly["validator: RDKit validate SMILES, set canonical_smiles;<br/>status=validated or failed"]
    ValidateOnly --> ValidateEnd["END: completed when valid; failed when invalid"]
    RunRecordExplain --> ExplainOnly["explainer: LLM report, template fallback on error"]
    ExplainOnly --> ExplainEnd["Supervisor marks completed; END with explanation"]
```

`ReactionState` is the payload shared through every node: request/task, original and canonical SMILES, conditions, authenticated `user_id`, uploaded/document IDs, ingestion results, retrieved evidence, prediction/confidence/mechanism/metadata, verification results/scores, human feedback, explanation, warnings, retry counters, current agent, workflow plan/index/next agent, and status. Agent steps return to the supervisor; the supervisor advances the plan, replaces it for a retry, or ends on `completed`/`failed`. A LangGraph `MemorySaver` checkpoint is used for interrupt/resume, while workflow runs, steps, and predictions are separately persisted when a user and database service are available. The runtime also emits `pre_reviewed` and `explained` statuses, which are not currently listed in the `ReactionState.status` type literal.

**Human-review implementation boundary:** the standard prediction plan includes `pre_review`. `/predict` sets `skip_human_review=true`, so it auto-approves. A direct interactive graph invocation can emit a pre-review interrupt, but feedback is recorded rather than applied as an edit/reject routing decision. Post-review middleware currently appends a recommendation warning; it does not dispatch the registered `human_review` agent. Its mechanism/context review predicates also depend on `retry_count["verifier"]`, which current retry routing does not increment. The API's Streamlit upload widget currently sends legacy `pdf_context` paths, which the API rejects unless `ALLOW_LEGACY_PDF_CONTEXT=true`; the supported production path is upload with `/documents/upload`, then pass the returned database UUID via `document_ids`.

**Tool wiring and auxiliary paths:** the active runtime paths are the agent callables described above; the registry's `tools` lists are descriptive and are not dynamically invoked by the supervisor. The retriever calls `hybrid_retrieve_context` directly. Retrieved chunks are used by verification and returned metadata; the current remote prediction payload and LLM fallback prompt do not include the retrieved chunk text. Chroma/BM25 helpers are rollback-only, while retrieval evaluation and end-to-end/QA scripts are offline operator/test pipelines rather than LangGraph agents.

### PDF ingestion, retrieval indexing, deletion, and reindexing

```mermaid
flowchart TD
    Upload["POST /documents/upload (authenticated, documents:write)"] --> Guard["Rate limit + content type / .pdf / signature checks;<br/>file-size and per-user quotas"]
    Guard --> StoreFile["Stream to user-scoped upload directory"]
    StoreFile --> Checksum["SHA-256 checksum + ownership validation"]
    Checksum --> Existing{"Same user/checksum active document?"}
    Existing -->|yes, compatible complete index| Reuse["Reuse indexed document; no PDF reparse"]
    Existing -->|yes, compatible manifest with missing embeddings| Repair["Load stored chunks → regenerate missing embeddings"]
    Existing -->|no or incompatible index| Extract["Extract or reuse stored page text + metadata"]
    Extract --> Split["Page-aware chunking; deterministic chunk IDs"]
    Split --> Config["Compute indexing configuration / fingerprint;<br/>choose new indexing_version"]
    Config --> Persist["Persist pages, chunks, manifest, expected manifest chunks"]
    Persist --> Embed["Generate configured embeddings in batches"]
    Repair --> VerifyIndex
    Embed --> VerifyIndex["Verify expected chunks, embedding count,<br/>model/revision/dimension, and fingerprint"]
    VerifyIndex --> IndexValid{"Index complete?"}
    IndexValid -->|no| RepairRequired["Mark manifest repair_required;<br/>preserve previous active version"]
    IndexValid -->|yes| Activate["Atomically activate verified version;<br/>update document indexing metadata"]
    Reuse --> UploadDone["Return checksum + db_document_id + indexing status"]
    Repair --> UploadDone
    Activate --> UploadDone
    RepairRequired --> IngestError["Return ingestion failure / repair state"]

    Reindex["POST /documents/{id}/reindex"] --> SamePipeline["Resolve stored user-owned file"]
    SamePipeline --> Checksum

    Predict["POST /predict with document_ids"] --> Resolve["Resolve UUIDs against authenticated user;<br/>require active, completed, indexed documents"]
    Resolve --> Query["Retriever builds chemistry query"]
    Query --> Search["PostgreSQL dense + FTS, user/document scoped"]
    Search --> Fuse["RRF → optional cross-encoder → cited context in ReactionState"]

    Delete["DELETE /documents/{id}"] --> Pending["Mark deletion_pending immediately;<br/>exclude from retrieval"]
    Pending --> Queue["Create cleanup_jobs row + audit log"]
    Queue --> Immediate["API background task may process job now"]
    Queue --> Poller["CleanupWorker polls due jobs"]
    Immediate --> Claim
    Poller --> Claim["Atomic claim / lease; heartbeat while running"]
    Claim --> Cleanup["Delete embeddings, chunks, pages, manifests;<br/>then delete owned file"]
    Cleanup --> CleanupOK{"All rows and file removed?"}
    CleanupOK -->|yes| Deleted["Mark document deleted + job completed;<br/>audit completion"]
    CleanupOK -->|no| Backoff["Mark cleanup_failed/job failed;<br/>sanitized error + capped exponential retry"]
    Backoff --> Poller

    UserDelete["DELETE /auth/me"] --> Deactivate["Deactivate account + revoke active API keys"]
    Deactivate --> DocumentJobs["Schedule each document cleanup + final user cleanup"]
    DocumentJobs --> Queue

    Retention["Operator runs index-retention script"] --> DryRun["Report eligible old inactive versions first"]
    DryRun --> Confirm{"Explicit --apply --yes?"}
    Confirm -->|no| ReportOnly["No deletion"]
    Confirm -->|yes| RetentionDelete["Delete only old inactive, unprotected versions;<br/>never active/rebuilding/pending/repair-required"]
```

### Authentication, shared infrastructure, and operations

```mermaid
flowchart LR
    User["User / client"] --> Register["POST /auth/register"]
    User --> Login["POST /auth/login"]
    Register --> CreateUser["Argon2 password hash + user + initial scoped API key"]
    Login --> Lockout["Login lockout check"]
    Lockout --> VerifyPwd["Verify password; clear or record failure"]
    VerifyPwd --> NewKey["Issue session API key"]
    User --> KeyOps["/auth/api-keys, /auth/me, logout, account deletion"]

    Request["Protected request with X-API-Key"] --> KeyAuth["Hash key lookup + active user/key checks"]
    KeyAuth --> Scope{"Required scope?"}
    Scope -->|missing / invalid| Reject["401 / 403"]
    Scope -->|valid| Route["Predict / document operation"]

    Login --> Limiter["Shared rate-limit store"]
    Route --> Limiter
    Limiter --> Redis["Redis sliding windows when configured"]
    Limiter -. no URL or configured fallback .-> Local["Per-process memory fallback"]
    Redis -. unavailable and failure mode=closed .-> FailClosed["503"]

    subgraph Lifecycle["FastAPI lifespan"]
        Startup["Configure logging + validate provider configuration"] --> WorkerStart{"cleanup worker enabled?"}
        WorkerStart -->|yes| Worker["Start CleanupWorker"]
        WorkerStart -->|no| API["Serve API"]
        Worker --> API
        API --> Shutdown["Stop worker + close rate-limit store"]
    end

    Probes["/health/live, /health, /health/db,<br/>/health/worker, /health/embedding,<br/>/health/storage, /health/rate-limit,<br/>/health/metrics"] --> Check["Dependency health + process metrics"]
    Check --> DB["PostgreSQL / pgvector"]
    Check --> Model["Remote prediction model"]
    Check --> Embed["Embedding provider"]
    Check --> Storage["User upload storage"]
    Check --> Redis
```

`/health/live` is the dependency-free API-process liveness probe; `/health`
is the application/dependency readiness probe (API, PostgreSQL, and
ReactionT5v2), and `/health/db` reports database/pgvector details. Configure
the deployment platform's liveness probe to `/health/live` and readiness probe
to `/health`. The additional health endpoints report database/pgvector details,
cleanup-worker progress, embedding and storage availability, rate-limit backend
health, and process-local request metrics.

### Offline QA, retrieval evaluation, and end-to-end smoke tests

```mermaid
flowchart LR
    PipelineQA["scripts/run_pipeline_qa.py"] --> QA["pytest tests/test_pipeline_qa.py"]
    QA --> QAScope["Validation matrix, preview payload, retry/review policies,<br/>original reactants/conditions, real local PDF extraction"]
    QAScope --> QAReports["JUnit XML + JSON + Markdown report"]
    QAScope -. remote prediction is mocked .-> NoModel["No external model calls"]

    Eval["scripts/run_retrieval_evaluation.py"] --> Fixture["Labeled fixture: user_id, document_ids,<br/>queries, relevant chunk IDs"]
    Fixture --> ExistingIndex["Search existing user-scoped index;<br/>no PDF re-ingestion or embedding regeneration"]
    ExistingIndex --> Strategies["dense / sparse / hybrid / hybrid_rerank"]
    Strategies --> Metrics["Precision@K, Recall@K, MRR, nDCG@K, latency"]
    Metrics --> EvalReport["JSON report or stdout"]

    FullE2E["scripts/run_e2e_full.py"] --> LiveAPI["Running FastAPI + PostgreSQL + prediction model"]
    LiveE2E["scripts/run_e2e_live.py"] --> LiveAPI
    LiveAPI --> E2ECases["Auth, scopes, request/health contracts,<br/>predictions, document authorization/isolation,<br/>and model-backed integration cases"]
    E2ECases --> E2EReport["Console + JSON report"]

    UIE2E["scripts/run_streamlit_e2e.py"] --> AppTest["Streamlit AppTest"]
    AppTest --> UIFlow["Register → render prediction form → submit prediction → logout"]
    UIFlow --> LiveAPI
    UIFlow --> UIReport["JSON report; optional test-user cleanup"]
```

These are verification/operator pipelines, not runtime agents. `run_pipeline_qa.py` uses deterministic fakes at the remote-model boundary; live API and UI smoke tests require their configured services. Index cleanup and retention operations are shown in the document lifecycle diagram above.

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
  - Can interrupt an interactive graph call; the API path auto-approves and current code does not apply edits/rejection decisions.

- Predictor agent
  - Forms the core reaction prediction step.
  - Uses the predictor tool class to preprocess, build prompts, and produce output.

- Verifier agent
  - Checks the predicted output for validity and consistency.
  - Combines RDKit-based validation with context and mechanism scoring.

- Explainer agent
  - Converts the workflow state into a readable explanation report.

- Supervisor agent
  - Orchestrates the workflow and manages middleware-driven retries and review recommendations.

### 2. Tools

- RDKit tool
  - Performs molecular validation and canonicalization.
  - Checks basic chemistry constraints and structural sanity.

- Prediction tool
  - Encapsulates the reaction prediction lifecycle.
  - Calls the configured remote reaction model and validates its response; an optional LLM fallback is guarded by SMILES and reaction checks.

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
  - Adds a human-review recommendation warning when its predicates match; it does not dispatch the `human_review` agent.

- Limits middleware
  - Currently returns `allowed=true`; it does not enforce a tool/model call cap.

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

- `GET /health/live` — API-process liveness probe (no dependency checks); use for platform liveness.
- `GET /health` — application/dependency readiness probe (API, PostgreSQL, ReactionT5v2); returns 503 when a dependency is unavailable and is the platform readiness endpoint.
- `GET /health/db` — PostgreSQL connectivity, pgvector version, `vector(384)` column, HNSW index, and required tables (supplemental readiness detail).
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
or use `closed` when protected routes must fail closed. Use `/health/live` for
the platform liveness probe and `/health` for the platform readiness probe.
Probe `/health/worker`, `/health/db`, `/health/embedding`, `/health/storage`,
`/health/rate-limit`, and `/health/metrics` as supplemental platform
diagnostics.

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
| Human review flow | Pre-review interrupt helper exists; `/predict` auto-approves, and post-review currently emits a warning rather than dispatching `human_review` |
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
- Apply pre-review edits/rejections and connect post-review recommendations to an interactive human-review path.
- Improve the Streamlit UI with conversation history, document management, and visualization.
