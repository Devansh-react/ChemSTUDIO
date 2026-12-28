# Final Backend Verification Report

**Date:** 2026-12-28  
**Worktree:** `D:\Chem_Procress_studio_impl` (branch `feature/approved-remediation`, HEAD `ea5682e5bca323138f47e55463b11aa8c19faa38` plus uncommitted remediation changes)  
**Original checkout:** `D:\Chem_Procress_studio` - not modified.  
**Scope:** Backend stabilization and verification before frontend integration. No frontend files modified. No ReactionT5v2 weights/adapter configuration, candidate ranking/selection logic, or approved API contracts changed without approval.

---

## 1. Executive status

All previously identified backend failures are resolved in the approved remediation worktree:

- `POST /predict` has durable 24-hour idempotency across workers/sessions with correct replay, conflict, concurrent-duplicate, failure-release, and expiry behavior; expired rows are reclaimed lazily and purged periodically by the cleanup worker.
- Optional mechanism handling no longer causes verification failures or retries; supplied mechanisms keep existing validation behavior.
- Authentication/API-key scopes are least-privilege (`["predict"]` defaults), explicitly validated, and enforced across prediction, document, history, and feedback routes.
- Cross-user prediction/feedback/document resources return 404; corrected SMILES are validated and RDKit-canonicalized; all API errors use the standardized envelope (health/readiness probes intentionally keep their readiness payloads).
- PostgreSQL migrations are verified on a fresh database through head `0002_idempotency_records`, including downgrade and re-upgrade.
- Redis integration is verified.
- The real local ReactionT5v2 model service at `http://127.0.0.1:8001` is exercised by the live suite (not mocked), which passes.

**Remaining test failures:** none.  
**Critical integration blockers:** none found in verified backend scope.  
**Production deployment prerequisites/caveats** are listed in Section 7; this report does not declare production readiness until those operational items are completed.

---

## 2. Confirmed work

### 2.1 Idempotency (`POST /predict`)

Implemented in `api/routes.py`, `database/service.py`, `database/models.py`, `alembic/versions/0002_idempotency_records.py`, with tests in `tests/test_idempotency.py`.

- Uses `Idempotency-Key` header (optional; trimmed, 1-255 chars, invalid → 400 `invalid_idempotency_key`).
- Scoped per user + endpoint (`POST /predict`) + key; durable PostgreSQL `idempotency_records` table with unique constraint `(user_id, endpoint, idempotency_key)` and 24-hour expiry.
- Atomic acquire via `INSERT ... ON CONFLICT DO NOTHING` and `SELECT ... FOR UPDATE`, verified across separate sessions/workers.
- Identical successful repeat returns stored status/body with `Idempotency-Replayed: true` without re-execution.
- Different payload with same key → 409 `idempotency_key_conflict`.
- Concurrent identical request while in flight → 409 `idempotency_request_in_progress`.
- **Only `response_model.success == True` outcomes are completed/cached for 24 hours.** Failed prediction responses (`success: false`, including model timeout/workflow caught failures) release the reservation so retrying the same key re-executes. Uncaught workflow exceptions also release the reservation and return the standard error envelope.
- Expired records are reclaimed/reprocessed on reuse; `purge_expired_idempotency_records` removes only expired rows. The cleanup worker invokes bulk purge at most once per `IDEMPOTENCY_PURGE_INTERVAL_SECONDS` (default 3600; `0` disables), reports the cumulative count in `idempotency_records_purged` in `/health/worker`, and enforces the interval throttle (tested).
- Request bodies and credentials are never stored; only a canonical payload SHA-256 hash and completed response body/status.

Verification matrix covered by `tests/test_idempotency.py` (9 tests, all passing):

| Scenario | Test |
|---|---|
| First request, identical repeat, different payload | `test_first_request_repeat_and_different_payload` |
| Invalid/empty/overlong header | `test_invalid_idempotency_key_headers_are_rejected` |
| Concurrent API duplicates execute once | `test_concurrent_api_duplicates_execute_once` |
| Model timeout releases key for retry | `test_model_timeout_failure_releases_key_for_retry` |
| Workflow exception envelope + release/retry | `test_workflow_exception_returns_envelope_and_releases_key` |
| 24h expiration reprocessing | `test_expired_idempotency_key_is_reprocessed` |
| Multi-worker/session atomicity | `test_idempotency_is_atomic_across_workers_and_sessions` |
| Expired/live purge scoping | `test_purge_expired_idempotency_records_removes_only_expired_rows` |
| Cleanup worker periodic purge + interval throttle | `test_cleanup_worker_purges_expired_idempotency_records` |

### 2.2 Prediction workflow and mechanism handling

- `mechanism` remains optional in `PredictionRequest`; absent mechanism yields `mechanism_validation: None` / `retrieved_context_validation: None` / `not_applicable` semantics rather than a failure or retry (`agents/verifier.py`, `middleware/*`, `graph` state flow), covered by `tests/test_optional_mechanism_advisory.py`.
- Supplied mechanism keeps the existing `>= 0.50` validation threshold and retry behavior (verified including low-score failure path).
- Empty-prediction verifier path unchanged.
- Response metadata is additive only (`workflow_run_id`, document/retrieval info, ranking and verification metadata) and JSONB-stored prediction metadata is consistent between `POST /predict` and history/detail endpoints.
- ReactionT5v2 payload contract, adapter/weights configuration, and candidate ranking/selection were not modified; live model tests confirm the unchanged `/predict/forward` request/response contract and rank/score preservation.
- No confidence is fabricated; unverified/failed outcomes persist honestly (`test_live_unverified_ranked_fallback_is_persisted_honestly` and live history assertions).

### 2.3 Authentication, scopes, ownership, and errors

- Registration and login issue keys with default scopes `["predict"]`.
- `POST /auth/api-keys`: omitted scopes default to `["predict"]`; requested scopes validated against supported set (`predict`, `validate`, `explain`, `documents:read`, `documents:write`, `reviews:read`, `reviews:write`); unsupported scopes rejected 422 `validation_error`; explicit `[]` preserved and grants no protected-route access; duplicates removed preserving order.
- Scope enforcement verified for:
  - `/predict` (`predict`, plus `documents:read` when `document_ids` is supplied)
  - `/documents/*` (`documents:write` for upload/delete/reindex, `documents:read` for list/detail/chunks)
  - `/predictions` and `/predictions/{run_id}[/{prediction_id}]` (`reviews:read`)
  - `/feedback` (`reviews:write`) and `/feedback/{run_id}` (`reviews:read`)
- Dedicated scoped keys are created in tests rather than weakening production scope rules (`tests/test_documents_api.py`, `tests/test_golden_pdf_e2e.py`, `tests/live/test_final_prototype_live.py`).
- Cross-user prediction/feedback accesses return 404 instead of 403.
- Feedback `correct` requires `edited_fields.prediction`, validates via RDKit, stores canonical SMILES, and remains audit-only (does not overwrite stored prediction or trigger retraining).
- Standardized error envelope `{error:{code,message,details,request_id,workflow_run_id}}` implemented in `api/errors.py` for all non-2xx responses (health/readiness probes intentionally return readiness payloads). `request_id` matches `X-Request-ID`; validation errors return structured `{field,message,type}` details; internal exception text is not leaked.
- Windows-safe live connection-failure test uses a real TCP listener that closes connections, yielding deterministic `PredictionConnectionError` on Windows and Linux.

### 2.4 Test-infrastructure fixes

- Rate-limit test isolation uses unique `X-Forwarded-For` client identities instead of mutating global limiter state (production limits unchanged).
- Live suite asserts prediction detail as a superset of `PredictionSummary` and uses scoped keys for workflow/history/feedback calls.

---

## 3. Files modified / added

### Tracked files modified (27)

```
.env.example
Config/settings.py
agents/verifier.py
api/auth.py
api/auth_routes.py
api/main.py
api/routes.py
database/chem_process_studio_schema.sql
database/database.py
database/models.py
database/service.py
middleware/interrupts.py
middleware/logging.py
middleware/post_review.py
middleware/retry.py
middleware/timeout.py
schemas/request.py
schemas/response.py
services/cleanup_worker.py
tests/live/test_final_prototype_live.py
tests/live/test_reaction_t5v2_live.py
tests/test_api_integration.py
tests/test_document_index_v2.py
tests/test_documents_api.py
tests/test_feedback_api.py
tests/test_golden_pdf_e2e.py
tests/test_request_protection.py
```

Diff summary: `27 files changed, 1404 insertions(+), 356 deletions(-)`.

### New files

```
alembic/versions/0002_idempotency_records.py
api/errors.py
tests/test_idempotency.py
tests/test_optional_mechanism_advisory.py
docs/BACKEND_INTEGRATION_CONTRACT.md
docs/production_readiness/FINAL_BACKEND_VERIFICATION_REPORT.md
```

No frontend files or files in `D:\Chem_Procress_studio` were modified.

---

## 4. Test results

All commands were run from `D:\Chem_Procress_studio_impl` using `D:\Chem_Procress_studio\.venv\Scripts\python.exe` with `PYTHONPATH=C:\Users\DELL\AppData\Local\Temp\opencode\chemstudio_pgvector`.

Environment:

- PostgreSQL container `chem-studio-postgres` healthy on `localhost:5432`
- Redis container `chem-studio-redis` healthy on `127.0.0.1:6379`
- Test DB: `postgresql+psycopg://chemstudio:chemstudio_dev@localhost:5432/chem_process_studio_test`
- Dependency/service fakes are used in the non-live suite; only the live suite talks to the real model service.

### 4.1 Final full non-live suite

```powershell
$env:PYTHONPATH = 'C:\Users\DELL\AppData\Local\Temp\opencode\chemstudio_pgvector'
$env:REDIS_TEST_URL = 'redis://127.0.0.1:6379/0'
& 'D:\Chem_Procress_studio\.venv\Scripts\python.exe' -m pytest tests --ignore=tests/live -q -rs
```

Result: **570 passed, 0 failed, 0 skipped, 3165 warnings in 147.34s (0:02:27), exit code 0.**

(An earlier run without `REDIS_TEST_URL` was 566 passed, 2 skipped; the two skipped tests were `tests/test_redis_integration.py`, which pass when Redis env is set. The final count includes the added auth-scope and cleanup-worker idempotency-purge tests.)

### 4.2 Targeted remediation suites (final batch)

```powershell
$env:PYTHONPATH = 'C:\Users\DELL\AppData\Local\Temp\opencode\chemstudio_pgvector'
$env:REDIS_TEST_URL = 'redis://127.0.0.1:6379/0'
& 'D:\Chem_Procress_studio\.venv\Scripts\python.exe' -m pytest `
  tests/test_api_integration.py tests/test_document_index_v2.py `
  tests/test_documents_api.py tests/test_feedback_api.py `
  tests/test_golden_pdf_e2e.py tests/test_idempotency.py `
  tests/test_optional_mechanism_advisory.py tests/test_redis_integration.py -q -rs
```

Result: **70 passed, 0 failed, 0 skipped, 1799 warnings in 59.49s, exit code 0.**

Additional focused runs:

- `tests/test_idempotency.py tests/test_worker_retention.py`: **16 passed**, 472 warnings in 30.73s (covers 9 idempotency tests, including cleanup-worker periodic purge/throttle, and worker retention)
- `tests/test_documents_api.py tests/test_optional_mechanism_advisory.py`: **11 passed**, 29 warnings in 23.89s
- `tests/test_golden_pdf_e2e.py`: **8 passed**, 654 warnings in 40.45s
- `tests/test_feedback_api.py`: **5 passed**
- `tests/test_document_index_v2.py`: **6 passed**
- `tests/test_redis_integration.py` with `REDIS_TEST_URL`: **2 passed** in 0.33s
- `scripts/validate_env_docs.py`: environment documentation OK (68 required variables documented, 75 entries in `.env.example`)

### 4.3 Live model-service suite (actual ReactionT5v2, not mocked)

Service precheck:

```
GET http://127.0.0.1:8001/health
{"status":"ok","device":"cpu","models":{"forward":true,"retrosynthesis":false,"yield":false}}
```

Command:

```powershell
$env:PYTHONPATH = 'C:\Users\DELL\AppData\Local\Temp\opencode\chemstudio_pgvector'
$env:REACTION_T5V2_LIVE_TEST = '1'
$env:REACTION_T5V2_ENDPOINT = 'http://127.0.0.1:8001'
& 'D:\Chem_Procress_studio\.venv\Scripts\python.exe' -m pytest tests/live -q -rs
```

Result: **9 passed, 0 failed, 0 skipped, 133 warnings in 84.47s (0:01:24), exit code 0.**

This suite performs real HTTP calls to `/predict/forward` on the local ReactionT5v2 service (HTTP 200, 5 candidates per call in prior logs) and verifies:

- Live health endpoint and forward request contract
- Multiple candidates preserving ranks and scores, parseable SMILES
- Real timeout and connection-failure error structuring
- End-to-end verified workflow with API, PostgreSQL persistence, and feedback
- Honest persistence of unverified ranked fallback without fabricated confidence
- Model-unavailable and invalid-SMILES error paths

Notes: local model service currently loads only the forward model (`retrosynthesis: false`, `yield: false`); the verified prediction workflow uses `reactiont5v2-forward`. Do not interpret the mocked non-live suite as live model verification; only Section 4.3 exercised the live service.

### 4.4 Redis integration

```powershell
$env:PYTHONPATH = 'C:\Users\DELL\AppData\Local\Temp\opencode\chemstudio_pgvector'
$env:REDIS_TEST_URL = 'redis://127.0.0.1:6379/0'
& 'D:\Chem_Procress_studio\.venv\Scripts\python.exe' -m pytest tests/test_redis_integration.py -q
```

Result: **2 passed, 0 failed, 0 skipped in 0.33s** (also included in full suite above).

---

## 5. Database migration verification

Verified with Alembic against a fresh dedicated database `chem_process_studio_migration_test` (scratch database dropped after verification; no impact on development/test data):

| Step | Command | Result |
|---|---|---|
| Upgrade fresh DB | `alembic upgrade head` | exit 0; head reached `0002_idempotency_records` |
| Current revision | `alembic current` | exit 0; `0002_idempotency_records (head)` |
| Drift check | `alembic check` | exit 0; `No new upgrade operations detected` |
| Downgrade | `alembic downgrade 0001_document_pgvector` | exit 0; `idempotency_records` absent |
| Re-upgrade | `alembic upgrade head` | exit 0; table present |
| Indexes after re-upgrade | schema inspection | `idx_idempotency_expires_at`, `idx_idempotency_user_endpoint`, `uq_idempotency_user_endpoint_key` |

`alembic/env.py` resolves `DATABASE_URL` from environment first; `alembic.ini` has a local default URL. Migration `0002_idempotency_records` is additive/reversible and matches the ORM model in `database/models.py` and schema SQL.

Bytecode/import sanity check:

```powershell
& 'D:\Chem_Procress_studio\.venv\Scripts\python.exe' -m compileall -q `
  Config database middleware services scripts utils api tests agents graph tools
```

Result: **exit code 0.**

---

## 6. Warnings and remaining issues

### Test failures
None. No skipped tests in the final full non-live run (with Redis env configured) and none in the live run.

### Non-blocking warnings (root causes)

- `datetime.datetime.utcnow()` deprecation warnings across `database/service.py` (including idempotency methods and prediction completion), `database/index_store.py`, cleanup services, and tests. Dominant source of the ~3165 warnings. Scheduled for future Python removal; should be migrated to `datetime.now(timezone.utc)` in a follow-up, but does not affect current behavior/tests.
- Pydantic v2 warning for class-based `Config` in `Config/settings.py` (should move to `ConfigDict`).
- Starlette/AnyIO `TestClient` deprecations (`anyio.abc.BlockingPortal`, etc.) from third-party test stack.
- `langchain-community` sunset deprecation in `tools/retrieval/pdf_loader.py`.
- Local model service reports only `forward: true`; `retrosynthesis`/`yield` are false in this environment.

No unresolved functional failures or root-cause bugs remain from the remediation scope.

---

## 7. Deployment blockers and production prerequisites

There is no remaining code/test blocker in the approved backend remediation scope. Before declaring the deployment production-ready, complete and verify these operational items (also documented in `docs/BACKEND_INTEGRATION_CONTRACT.md`):

1. **PostgreSQL + pgvector**: provision target database with `pgvector`; back up; run `alembic upgrade head`; confirm `alembic current` = `0002_idempotency_records (head)` and `alembic check` clean. Use baseline stamping only for pre-Alembic databases as documented in README.
2. **ReactionT5v2 service**: deploy a reachable production endpoint with required forward model loaded; set `REACTION_T5V2_ENDPOINT`; confirm backend `GET /health` returns 200 (it checks DB + model readiness) and `/health/live` remains process-only.
3. **LLM providers**: provide production Mistral/Nemotron secrets via secret manager and set `REQUIRE_LLM_API_KEYS=1` so startup fails if no key is usable.
4. **Redis**: set `REDIS_URL` for multi-worker shared rate limiting and login lockout; choose `RATE_LIMIT_REDIS_FAILURE_MODE` (`fallback` vs `closed`) deliberately. Without Redis, limits are per process.
5. **Persistent shared upload storage**: mount persistent volume at `CHEMSTUDIO_UPLOAD_DIRECTORY` (e.g., `/app/database/uploads`) shared by all API/worker replicas.
6. **Cleanup worker**: keep `CLEANUP_WORKER_ENABLED=true` in API processes or disable there and run a dedicated `python scripts/run_cleanup_worker.py`; monitor `/health/worker`.
7. **Idempotency table maintenance**: the cleanup worker now invokes `DatabaseService.purge_expired_idempotency_records()` at most once per `IDEMPOTENCY_PURGE_INTERVAL_SECONDS` (default 3600; `0` disables). Ensure the cleanup worker is running (in-process or dedicated) so expired rows are bounded; lazy expiry still applies on key reuse if bulk purge is disabled.
8. **Network security**: terminate TLS at ingress; set exact `CORS_ORIGINS` for the deployed frontend (wildcard `*` is filtered out; credentials disabled); keep `ALLOW_LEGACY_PDF_CONTEXT=false`; ensure a trusted reverse proxy overwrites `X-Forwarded-For` because rate limiting/audit IPs derive from it.
9. **Container readiness**: use `GET /health` for readiness (not `/health/live`, which is liveness only); Docker runs as non-root `chemstudio` and expects port 8000.
10. **Committed changes**: all remediation changes and docs are currently uncommitted in the worktree; review/commit via the normal branch workflow before merge/deploy.

---

## 8. Integration contract document

Created `docs/BACKEND_INTEGRATION_CONTRACT.md` covering:

- Base URLs, auth headers, registration/login, key creation/revocation, default `["predict"]` scopes, supported scopes, route-to-scope matrix
- `POST /predict` request/response schema, optional mechanism, `document_ids`, deprecated `pdf_context`, failed-prediction semantics
- `Idempotency-Key` semantics, replay header, 409 conflict/in-progress codes, failed-outcome release, 24h expiry
- Document upload/list/detail/chunks/reindex/delete and the `document_id` (checksum) vs `db_document_id` (UUID) distinction
- Prediction history/detail routes and feedback routes including `correct` SMILES rules and audit-only behavior
- Error envelope, status-code mappings, custom error codes, `X-Request-ID` correlation
- CORS settings and headers, timeouts/limits, environment variable reference
- Migration commands, required infrastructure, container notes, recommended frontend flow and request examples

---

## 9. Conclusion

Backend remediation scope is verified and green: **570 passed** (non-live full suite, 0 skipped), **9 passed** (live ReactionT5v2 integration suite), Redis integration **2 passed**, migration upgrade/check/downgrade/re-upgrade successful, compile check clean, and environment documentation validation clean. The backend is ready for frontend integration against the documented contract, subject to completing the operational deployment prerequisites in Section 7 before production traffic.
