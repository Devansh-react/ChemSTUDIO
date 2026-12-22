# Phase 1 Implementation Report

**Status:** Phase 1 implementation complete, pending review and explicit approval before Phase 2.

**Repository:** `D:\Chem_Procress_studio`

**Scope completed:** Optional-mechanism prediction request contract, mocked ReactionT5v2 adapter boundary, explicit configuration and legacy Modal fallback removal, health-check integration, focused mocked tests, and an additive database design document.

**Phase 2 boundary:** No candidate-level chemistry validation, ProductRanker/ranking, dynamic weights, candidate persistence, database migrations, full supervisor integration, or candidate-selection UI was implemented.

---

## 1. Summary of changes

| Area | Outcome |
| --- | --- |
| Request contract | `mechanism` is optional and never required or inferred. Existing `reactants`, `conditions`, `pdf_context`, `document_ids`, and `metadata` fields are preserved. |
| ReactionT5v2 adapter | New adapter calls confirmed `GET /health` and `POST /predict/forward` contracts, sends only the four confirmed payload keys, normalizes candidates without probability conversion, and returns structured errors. |
| Configuration | Explicit `REACTION_T5V2_ENDPOINT`, `REACTION_T5V2_TIMEOUT`, `REACTION_T5V2_NUM_BEAMS`, and `REACTION_T5V2_NUM_RETURN_SEQUENCES` settings added. No default or fallback to the retired Modal endpoint. |
| Predictor compatibility | Existing `ReactionPredictor` import and caller boundary retained. It routes to the adapter when `REACTION_T5V2_ENDPOINT` is configured and supports only an explicit non-Modal legacy endpoint otherwise. |
| Health integration | `/health` probes the model service `/health` route without inference, distinguishes app vs model dependency status, and returns 503 when the model is unavailable. `/health/live` remains dependency-free. |
| Database design | `PHASE_1_DATABASE_DESIGN.md` proposes the additive `PredictionCandidate` / `prediction_candidates` table. No database tables, ORM models, SQL schema files, or migrations were modified or executed. |
| Tests | Focused mocked Phase 1 tests added; outdated missing-mechanism assertions updated without weakening missing-input coverage. All required tests and the full suite pass in this environment. |

---

## 2. Files modified and created

### Modified

- `schemas/request.py` — made `mechanism` optional (`str | None`, default `None`); preserved `reactants`, `conditions`, `pdf_context`, `document_ids`, and `metadata`.
- `Config/settings.py` — added explicit ReactionT5v2 settings, `extra="ignore"`, and compatibility `model_endpoint` property returning `""` so no old Modal URL is exposed through Settings.
- `agents/predictor.py` — removed the required-mechanism validation; mechanism may be omitted and is never inferred (`Not provided` is used in the fallback prompt when absent); existing call boundary remains `ReactionPredictor`.
- `tools/prediction/Rxn_predict_tool.py` — dual-mode `ReactionPredictor`: ReactionT5v2 mode via the adapter when `REACTION_T5V2_ENDPOINT` is set, explicit non-Modal legacy mode otherwise; added `resolve_legacy_model_endpoint()` that rejects `modal.run`; T5v2 candidate normalization selects the lowest `model_rank` for legacy `prediction`, leaves `confidence` as `None`, and preserves candidates/model/task metadata.
- `api/main.py` — `_model_health()` checks ReactionT5v2 configuration/health first (with explicit legacy non-Modal compatibility), uses only `check_health` and never inference; `/health/live` untouched; `/health` persists separate `api`, `database`, and `model` statuses.
- `.env.example` — documents the explicit `REACTION_T5V2_*` settings (blank endpoint) and legacy `MODEL_*` compatibility behavior.
- `tests/test_predictor_tool.py` — replaced the obsolete missing-mechanism rejection case with invalid-input coverage, isolated legacy tests from `REACTION_T5V2_ENDPOINT`, and added a payload-without-mechanism test.
- `tests/test_api_integration.py` — explicitly configured a T5v2 endpoint in the health-only model test so the health probe matches the new explicit-configuration contract.
- `tests/test_e2e_scenarios.py` — updated the old missing-mechanism 422 assertion to verify the request is accepted with `mechanism: null`; missing `reactants` remains 422 and radical/empty SMILES rejection remains covered.

### Created

- `tools/prediction/reaction_t5v2_adapter.py` — new ReactionT5v2 HTTP adapter and endpoint resolver.
- `tests/test_phase1_prediction_request.py` — request schema, state creation, and optional-mechanism workflow tests.
- `tests/test_reaction_t5v2_adapter.py` — mocked adapter request/response, condition flattening, no-RAG-leakage, malformed input, error mapping, health, and route-probe tests.
- `tests/test_reaction_t5v2_config_and_health.py` — settings/environment, no-Modal-fallback, predictor-boundary, `/health` vs `/health/live`, and injected-fixture compatibility tests.
- `tests/test_phase1_database_design.py` — static compatibility checks that no candidate table/migration exists in Phase 1 and that the design document covers the required contract.
- `PHASE_1_DATABASE_DESIGN.md` — additive future candidate table design, ER diagram, DDL proposal, policies, migration/rollback notes, examples, and query examples.
- `PHASE_1_IMPLEMENTATION_REPORT.md` — this report.

No changes were made to `database/models.py`, `database/service.py`, `database/chem_process_studio_schema.sql`, or `alembic/` as part of Phase 1.

---

## 3. Design decisions

### 3.1 Prediction request contract

- `PredictionRequest` requires `reactants: str` and accepts optional `conditions`, `pdf_context`, `document_ids`, and `metadata`.
- `mechanism` is optional (`None` by default). Existing clients that send a mechanism string remain compatible.
- Mechanism is not inferred when omitted. The predictor receives `None`; legacy mode omits the `mechanism` payload key when it is not provided, and the LLM fallback prompt renders `Mechanism: Not provided`.
- No filesystem path fields were introduced. Existing `document_ids` authenticated retrieval and legacy `pdf_context` behavior remain intact.
- Existing condition fields are not silently discarded: in ReactionT5v2 mode, all non-empty condition fields (including unknown keys) are deterministically flattened into the confirmed `reagent` string. Known fields use a stable order (`reagent`/`reagents`, oxidant, reducing agent, catalyst, solvent, temperature, pressure, time), followed by other keys in insertion order.

### 3.2 ReactionT5v2 adapter boundary

- Confirmed endpoints:
  - `GET /health` for health checks.
  - `GET /`, `GET /models`, `GET /v1/models` for optional read-only discovery probes.
  - `POST /predict/forward` for forward prediction.
- Confirmed request payload has exactly four keys:
  ```json
  {
    "reactant": "...",
    "reagent": "",
    "num_beams": 5,
    "num_return_sequences": 5
  }
  ```
- RAG text, `retrieved_context`, PDF context, document IDs, metadata, and mechanism hints are never sent to the model service. Extra keyword arguments passed to the adapter are ignored for transport.
- Normalized success shape:
  ```json
  {
    "success": true,
    "model": "ReactionT5v2-base",
    "task": "forward",
    "candidates": [
      {"model_rank": 1, "smiles": "CC=O", "model_score": -0.12}
    ],
    "metadata": {"candidate_count": 1}
  }
  ```
- Response validation checks: object root, `predictions` is a non-empty list, each prediction is an object, `rank` is a positive non-boolean integer and unique within the response, `smiles` is a non-empty string, `score` is a finite non-boolean number, and `model`/`task` are strings or `None` when present. Missing/empty predictions and malformed bodies produce a structured `invalid_response` error rather than fabricated candidates.
- `rank` is preserved as `model_rank`; raw `score` is preserved as `model_score`. Scores are never converted to probabilities, clamped, or copied into `confidence` or ranking scores.
- Structured failures use `{success: false, model, task, candidates: [], metadata: {candidate_count: 0}, error: {type, message, status_code}}`. Error types include `timeout`, `connection_error`, `http_error`, `invalid_json`, `invalid_response`, and `validation_error`. `predict_or_raise` raises typed exceptions for callers that prefer exceptions; `predict_forward` returns the failure envelope.
- Configuration resolution reads only `REACTION_T5V2_ENDPOINT` (or an explicitly injected endpoint), never legacy `MODEL_ENDPOINT`.

### 3.3 Configuration and legacy fallback safety

- Added settings:
  - `reaction_t5v2_endpoint: str = ""`
  - `reaction_t5v2_timeout: float = 60.0`
  - `reaction_t5v2_num_beams: int = 5`
  - `reaction_t5v2_num_return_sequences: int = 5`
- Endpoint, timeout, beam count, and return sequence count are validated when constructing the adapter (positive finite timeout; positive integers for generation settings).
- Legacy `MODEL_ENDPOINT` support remains only for an explicitly configured non-Modal endpoint with the old `/predict` contract. Any endpoint containing `modal.run` is rejected by `resolve_legacy_model_endpoint()` and `Settings.model_endpoint` returns `""`, so an old `.env` Modal URL cannot silently receive traffic or health checks.
- `ReactionPredictor` remains the integration boundary used by `agents.predictor` and `api.main`. Tests can continue patching `agents.predictor.ReactionPredictor` and `api.main.ReactionPredictor`.

### 3.4 Health integration

- `GET /health/live` remains dependency-free and always reports API liveness (`{"status": "ok", "api": "available"}`).
- `GET /health` reports separate `api`, `database`, and `model` sections. Model status includes `configured`, `available`, and sanitized `detail`.
- When no endpoint is configured, model status returns `configured: false`, `available: false` without network access, and `/health` returns 503 for readiness.
- When ReactionT5v2 is configured, the health check calls only `GET /health` with a short timeout; it never submits a reaction. Connection failures, HTTP failures, or constructor/configuration errors produce `available: false` without raising.
- App liveness remains independent of model availability; model dependency failure does not make `/health/live` fail.

### 3.5 Database design boundary

- Phase 1 adds only `PHASE_1_DATABASE_DESIGN.md`. It defines the future additive `PredictionCandidate` table and explicitly defers ORM/schema/migration work.
- Candidate ranking fields remain nullable until Phase 3. `model_score` stays raw and is never treated as a probability. `Prediction.prediction` remains the authoritative selected product for backward compatibility.

---

## 4. API and adapter examples

### 4.1 `POST /predict` minimal request without mechanism

Request (authenticated; mechanism omitted):

``` http
POST /predict
X-API-Key: <api-key>
Content-Type: application/json

{
  "reactants": "CCO",
  "conditions": {
    "solvent": "DMF",
    "temperature": "25 C"
  },
  "metadata": {
    "origin": "ui"
  }
}
```

Legacy-compatible request with mechanism and authenticated document retrieval:

``` json
{
  "reactants": "CCBr.[Na+].[C-]#N",
  "mechanism": "SN2",
  "conditions": {"solvent": "DMF"},
  "document_ids": ["00000000-0000-0000-0000-000000000001"],
  "pdf_context": [],
  "metadata": {"origin": "ui"}
}
```

Representative `/predict` response when ReactionT5v2 is configured (certain workflow/explanation/verification fields abbreviated for readability):

``` json
{
  "success": true,
  "prediction": "N#CCC",
  "confidence": null,
  "mechanism": null,
  "explanation": "...",
  "verification": {"results": {}, "scores": {}},
  "metadata": {
    "model": "ReactionT5v2-base",
    "task": "forward",
    "candidates": [
      {"model_rank": 1, "smiles": "N#CCC", "model_score": -0.4},
      {"model_rank": 2, "smiles": "CC=O", "model_score": -2.3}
    ],
    "candidate_count": 2,
    "selected_model_rank": 1,
    "selected_model_score": -0.4
  },
  "warnings": []
}
```

`prediction` remains the selected product (lowest `model_rank` in Phase 1); `confidence` remains `null` for ReactionT5v2 because raw model scores are not probabilities.

### 4.2 Adapter request to ReactionT5v2

``` http
POST {REACTION_T5V2_ENDPOINT}/predict/forward
Content-Type: application/json

{
  "reactant": "CCO",
  "reagent": "solvent: DMF; temperature: 25 C",
  "num_beams": 5,
  "num_return_sequences": 5
}
```

### 4.3 Adapter normalized response

``` json
{
  "success": true,
  "model": "ReactionT5v2-base",
  "task": "forward",
  "candidates": [
    {"model_rank": 1, "smiles": "CC=O", "model_score": -0.12},
    {"model_rank": 2, "smiles": "C=C", "model_score": -1.5}
  ],
  "metadata": {"candidate_count": 2}
}
```

### 4.4 Structured adapter failure

``` json
{
  "success": false,
  "model": null,
  "task": null,
  "candidates": [],
  "metadata": {"candidate_count": 0},
  "error": {
    "type": "invalid_response",
    "message": "Prediction API returned no predictions.",
    "status_code": null
  }
}
```

### 4.5 Health examples

`GET /health/live` (always dependency-free):

``` json
{"status": "ok", "api": "available"}
```

`GET /health` when database and model are available:

``` json
{
  "status": "ok",
  "api": "available",
  "database": "available",
  "model": {
    "configured": true,
    "available": true,
    "detail": null
  }
}
```

`GET /health` when ReactionT5v2 is not configured or unavailable returns HTTP 503:

``` json
{
  "status": "degraded",
  "api": "available",
  "database": "available",
  "model": {
    "configured": false,
    "available": false,
    "detail": "Prediction model endpoint is not configured."
  }
}
```

---

## 5. Test execution and results

### Environment

- Python: `py -3.11` (the project `.venv` Python 3.12 lacked `pgvector`, so `py -3.11` was used consistently).
- PostgreSQL 15 with pgvector and Redis were started for testing via `docker compose up -d` in `database/`:
  - `chem-studio-postgres` healthy on `localhost:5432` (`pgvector/pgvector:pg15`).
  - `chem-studio-redis` healthy on `localhost:6379`.
- Test database was created/reset by `tests/conftest.py` as needed. Tests passed; there were no environmental failures.
- Warnings reported by pytest are pre-existing dependency/framework deprecations (`Config/settings.py` Pydantic class-based `Config`, RDKit `MolStandardize` deprecations, `langchain-community` sunset notice, pypdf cryptography ARC4 notice).

### Required focused tests (each command run individually)

| Command | Result |
| --- | --- |
| `py -3.11 -m pytest tests/test_predictor_tool.py -q` | **27 passed**, 1 warning in 1.04s |
| `py -3.11 -m pytest tests/test_prediction_pipeline.py -q` | **4 passed**, 10 warnings in 27.29s |
| `py -3.11 -m pytest tests/test_rdkit_tool.py -q` | **23 passed**, 8 warnings in 1.11s |
| `py -3.11 -m pytest tests/test_reagent_resolver.py -q` | **8 passed** in 0.73s |
| `py -3.11 -m pytest tests/test_pipeline_qa.py -q` | **30 passed**, 10 warnings in 5.98s |
| `py -3.11 -m pytest tests/test_api_startup.py -q` | **1 passed**, 10 warnings in 32.27s |

### Combined focused + new Phase 1 tests

```powershell
py -3.11 -m pytest tests/test_phase1_prediction_request.py tests/test_reaction_t5v2_adapter.py tests/test_reaction_t5v2_config_and_health.py tests/test_phase1_database_design.py tests/test_predictor_tool.py tests/test_prediction_pipeline.py tests/test_rdkit_tool.py tests/test_reagent_resolver.py tests/test_pipeline_qa.py tests/test_api_startup.py -q
```

Result: **169 passed, 11 warnings in 45.34s**.

### Additional compatibility suites

```powershell
py -3.11 -m pytest tests/test_llm_fallback.py tests/test_model_endpoint_integration.py tests/test_api_integration.py tests/test_e2e_scenarios.py -q
```

Result: **78 passed, 11 warnings in 154.62s**.

### Full test suite (PostgreSQL with pgvector available)

```powershell
py -3.11 -m pytest -q
```

Result: **347 passed, 2 skipped, 11 warnings in 128.71s**.

The 2 skipped tests are the live Redis integration tests in `tests/test_redis_integration.py`, which are conditionally skipped by their existing marker because `REDIS_TEST_URL` is not configured. They are not failures.

---

## 6. Database design summary

Full design: `PHASE_1_DATABASE_DESIGN.md`.

- Proposed additive table: `prediction_candidates` (`PredictionCandidate`).
- Core columns: `id`, `prediction_id`, `model_rank`, `product_smiles`, `canonical_smiles`, `model_score`, `chemical_valid`, `validation_results`, nullable `ranking_score`, nullable `ranking_breakdown`, nullable `ranking_reasons`, `is_selected`, `metadata`, `created_at`.
- Foreign key `prediction_id -> predictions.id ON DELETE CASCADE`; deletion of a workflow run cascades through predictions to candidates.
- Constraints/indexes:
  - Unique `(prediction_id, model_rank)` (`uq_prediction_candidates_prediction_rank`).
  - `idx_prediction_candidates_prediction` on `prediction_id`.
  - Partial unique `idx_prediction_candidates_selected` on `(prediction_id) WHERE is_selected IS TRUE` (at most one selected candidate).
  - Partial unique `uq_prediction_candidates_canonical` on `(prediction_id, canonical_smiles) WHERE canonical_smiles IS NOT NULL` enforcing the duplicate canonical SMILES policy.
- Duplicate canonical SMILES policy: invalid rows keep `canonical_smiles = NULL` and are retained individually; valid duplicates are merged deterministically at persistence time by keeping the lowest `model_rank` and recording merged raw candidates in `metadata.duplicates`.
- Ranking fields remain nullable and unpopulated until Phase 3; no `[0, 1]` constraint is placed on `model_score` or `ranking_score`.
- No duplicate workflow metadata: workflow/user/input/conditions remain on `workflow_runs`/`predictions` and candidates join through `prediction_id`.
- Backward compatibility: `predictions.prediction` remains the authoritative selected product; existing rows with no candidates fall back to it; selection updates synchronize `is_selected` and `predictions.prediction` in one transaction.
- Includes ER diagram, table definitions, DDL proposal, additive migration/rollback notes, sample rows, and query examples.
- **No production database table, ORM model, SQL schema file, or migration was added or modified in Phase 1.**

---

## 7. Known issues and limitations

- No live ReactionT5v2 service was contacted during implementation or tests; all adapter and health tests use mocked HTTP transports or local test servers. Production deployment must explicitly set `REACTION_T5V2_ENDPOINT`.
- With `REACTION_T5V2_ENDPOINT` blank (the default in `.env.example`), `/predict` cannot run prediction and `/health` reports the model unavailable (503) by design. `/health/live` remains healthy.
- `.env` in the local checkout contains an old `MODEL_ENDPOINT` Modal URL. It is deliberately ignored by `resolve_reaction_t5v2_endpoint()` and rejected by `resolve_legacy_model_endpoint()`; this prevents accidental Modal traffic without requiring edits to the user's local `.env`.
- Candidate-level validation, ranking, and candidate persistence are intentionally absent until Phase 2/3. Phase 1 keeps the candidate list only in prediction metadata for the immediate response.
- Explicit non-Modal legacy `MODEL_ENDPOINT` endpoints remain supported for migration compatibility; they continue to use the old `/predict` single-product contract.
- Pydantic v1-style `Config` and RDKit deprecation warnings remain from existing code/dependencies; not changed in Phase 1.
- The two Redis integration tests are skipped unless `REDIS_TEST_URL` is configured.

---

## 10. Phase boundary confirmation

**No Phase 2 work has started.** Phase 1 stopped at the adapter boundary, request/configuration/health updates, mocked tests, and the database design document. The repository does not include candidate-level chemistry validation, ProductRanker/ranking, dynamic weights, candidate persistence code, `PredictionCandidate` ORM/table/migration, full supervisor integration, or candidate-selection UI. Work is paused here pending review and explicit approval for Phase 2.

---

## 9. Phase 1 Review Improvements (complete)

Six Phase 1 review improvements were implemented, tested, and documented on branch `feature/ci-cd-pipeline`:

### 9.1 Duplicate foreign-key definition removed
- `PHASE_1_DATABASE_DESIGN.md`: Removed the inline `mapped_column(ForeignKey(...))` from `PredictionCandidate.prediction_id`. Kept exactly one named `ForeignKeyConstraint` (`fk_prediction_candidates_prediction`, `["prediction_id"] -> ["predictions.id"] ON DELETE CASCADE`) in `__table_args__`, plus a single matching `FOREIGN KEY (prediction_id)` in the DDL block. Added an explanatory comment.
- `tests/test_phase1_database_design.py::test_design_document_defines_candidate_foreign_key_exactly_once`: asserts exactly one `ForeignKeyConstraint(`, no inline `ForeignKey(`, and exactly one DDL `FOREIGN KEY (prediction_id)`.

### 9.2 Candidate-selection transaction hardened
- `PHASE_1_DATABASE_DESIGN.md`: Replaced the weak selection SQL with a concurrency-safe `select_prediction_candidate` PL/pgSQL function that:
  - Locks the parent `predictions` row `FOR UPDATE` before touching candidate rows.
  - Verifies candidate ownership (`c.prediction_id = p_prediction_id`), `chemical_valid IS TRUE`, and non-null `canonical_smiles`.
  - Enforces exactly one updated candidate row via `GET DIAGNOSTICS ... = ROW_COUNT` checks (≥2 update count checks and ≥2 `IF <> 1 THEN` guards).
  - Updates `is_selected` on `prediction_candidates` and `predictions.prediction` atomically in the same function.
  - Raises exceptions (roll back) on any validation or row-count mismatch.
  - Removed the old unsafe `SET prediction = (SELECT product_smiles ...)` SQL.
- `tests/test_phase1_database_design.py::test_selection_transaction_is_atomic_validated_and_concurrency_safe`: asserts parent `FOR UPDATE` precedes candidate updates, ownership/validation checks, row-count enforcement, synchronized `predictions.prediction` update, rollback documentation, and removal of the old unsafe SQL.

### 9.3 Opt-in live ReactionT5v2 integration tests
- `tests/live/test_reaction_t5v2_live.py`: New opt-in live integration module gated on `REACTION_T5V2_LIVE_TEST` (`1`/`true`/`yes`/`on`) AND `REACTION_T5V2_ENDPOINT`. Skips in normal CI. Covers `GET /health`, `POST /predict/forward` request contract (four-key payload), multiple candidates with exact rank/score preservation vs raw response, RDKit-parseable SMILES, real-socket timeout (`PredictionTimeoutError`) and connection-refused (`PredictionConnectionError`) handling returning structured failure envelopes.
- `tests/conftest.py`: Registered the `live` pytest marker.
- `tests/test_ci_cd_config.py`: Asserts PR workflows and the deploy workflow never reference `REACTION_T5V2_LIVE_TEST` or `tests/live`, and that the deploy test command excludes `--ignore=tests/live`.
- `docs/CI_CD_SETUP.md`: Documents live-test gating and how to run them manually against a real service.

### 9.4 CI/CD workflow verification
- `.github/workflows/deploy.yml`: Webhook payload now carries `health.liveness_path: /health/live` and `health.readiness_path: /health`. Deploy test command excludes `tests/live`.
- `.github/workflows/pr-validation.yml` and `docker-validation.yml`: Left untouched (already valid); PR validation runs unit/integration/API-health/code-quality jobs, isolated `_test` DB only, clean-DB Alembic checks, Redis integration tests, mocked model health, and never pushes PR images.
- `tests/test_ci_cd_config.py`: Extended with tests for opt-in live-test gating/separation, no AWS static access keys, GitHub OIDC documentation, and liveness/readiness probe configuration in docs/workflow/readme/Dockerfile.
- `docs/CI_CD_SETUP.md`: Added "Opt-in live ReactionT5v2 integration tests", "Cloud credentials and AWS OIDC" (no AWS today; OIDC if added), and explicit platform liveness (`/health/live`) vs readiness (`/health`) probe mapping.
- `scripts/validate_env_docs.py` + `.env.example`: 67 required variables documented (validated OK).
- Deployment: `main` push + `workflow_dispatch`, authorize `refs/heads/main`, tests first, SHA-tagged registry image, provider-agnostic webhook, bounded backoff health checks, diagnostics/artifacts, failure propagation, no hardcoded registry/credentials/endpoints, separate `staging`/`production` environments, manual rollback documented (no auto-rollback).
- GitHub-hosted verification: PR #6 checks must still be observed on GitHub before considering workflows verified.

### 9.5 Adapter observability logging
- `tools/prediction/reaction_t5v2_adapter.py`: Added `_safe_endpoint_identifier()` (origin-only, strips userinfo/query/fragment), `_log_health_check()` (duration, safe endpoint origin/route, method, status code, outcome), and `_log_prediction_outcome()` (duration, safe endpoint origin/route, HTTP status, candidate count, timeout/connection/invalid-response details). Never logs payloads, SMILES, user data, response bodies, or secrets. `predict_or_raise` logs validation errors, failures, and successes; `check_health` logs timeouts/connection failures/unhealthy responses.
- `middleware/logging.py`: `JsonFormatter` now emits `endpoint`, `route`, `candidate_count`, `error_type`, and `detail` fields.
- `tests/test_reaction_t5v2_adapter.py`: Extended with caplog assertions for sanitized observability fields (success, timeout, connection failure, HTTP error status, invalid response, invalid JSON, health failure) and `JsonFormatter` field emission. Verifies secrets, reactants, reagents, document IDs, and response bodies never appear in logs.

### 9.6 Liveness vs readiness health-check semantics clarified
- `api/main.py`: `/health/live` docstring marks it as API-process liveness (never touches database/model deps); `/health` docstring marks it as application/dependency readiness returning 503 when a dependency is unavailable.
- `scripts/post_deploy_healthcheck.py`: Probes liveness (`/health/live`) first, then readiness (`/health`), then supplementary `/health/db`, then `/openapi.json`. Uses `LIVENESS_PATH`/`READINESS_PATH`/`DATABASE_DETAILS_PATH`/`OPENAPI_PATH` constants. Classifies failures as `application`, `database`, `reaction_t5v2`, or `prediction_endpoint`. Sanitizes base URLs in reports.
- `Dockerfile`: Container `HEALTHCHECK` probes `/health/live` only.
- `.github/workflows/deploy.yml`: Webhook payload carries liveness/readiness probe paths.
- `docs/CI_CD_SETUP.md`: Explicit platform probe mapping with a "Do not swap them" warning; diagnostic endpoints listed as supplemental.
- `Readme.MD`: `/health/live` as platform liveness probe, `/health` as platform readiness probe, `/health/db` as supplemental detail.
- `tests/test_reaction_t5v2_config_and_health.py`: Added `test_liveness_probe_does_not_touch_model_or_database`.
- `tests/test_ci_cd_config.py`: Extended to assert probe paths, ordering, and documentation.

### 9.7 Local validation results
| Check | Result |
|-------|--------|
| `tests/test_phase1_database_design.py` | passed |
| `tests/test_reaction_t5v2_adapter.py` | passed |
| `tests/test_reaction_t5v2_config_and_health.py` | passed |
| `tests/test_ci_cd_config.py` | passed |
| `tests/live/test_reaction_t5v2_live.py` | skipped (no live endpoint configured) |
| Full suite (`tests database/test_database.py --ignore=golden --ignore=tests/live`) | **378 passed, 8 skipped** |
| `scripts/validate_env_docs.py` | **67 required variables documented OK** |
| `pip check` | OK (previously) |
| Clean-DB `alembic upgrade head` / `alembic check` | OK (previously) |
| Local CPU-only Docker image build | paused pending user approval |

---

## 8. Phase boundary confirmation
