# Chem Process Studio - Backend Integration Contract

**Audience:** Frontend engineers integrating the Chem Process Studio UI with the FastAPI backend.  
**Backend branch:** `feature/approved-remediation`  
**Contract status:** Verified against the backend test suite and live local model-service suite on 2026-12-28.

This document is the client-facing contract for authentication, prediction, documents, history, feedback, errors, idempotency, CORS, timeouts, configuration, and deployment prerequisites. It does not change any approved architectural decision; it records the implemented and verified behavior.

---

## 1. Base URLs and entry points

| Service | Local URL | Notes |
|---|---|---|
| Backend API | `http://127.0.0.1:8000` | `python -m api`, host/port from `CHEMSTUDIO_HOST` / `CHEMSTUDIO_PORT` |
| OpenAPI UI | `http://127.0.0.1:8000/docs` | Interactive schema |
| OpenAPI JSON | `http://127.0.0.1:8000/openapi.json` | Includes `ErrorEnvelope` on non-health operations |
| ReactionT5v2 inference service | `http://127.0.0.1:8001` | Local verification instance; configured by `REACTION_T5V2_ENDPOINT` |
| Default allowed browser origins | `http://localhost:8501`, `http://127.0.0.1:8501` | See CORS section |

All application endpoints are JSON unless noted (document upload is `multipart/form-data`). Health probes are unauthenticated; every other route requires `X-API-Key`.

---

## 2. Authentication and API key scopes

### 2.1 Header

Every protected request must send:

```http
X-API-Key: <raw api key>
```

There is no Bearer-token or cookie authentication. The backend stores only a SHA-256 hash of the key; the raw key is returned only once, when created.

Authentication failures:

| Condition | HTTP | `error.code` |
|---|---|---|
| Missing key | 401 | `unauthorized` |
| Unknown key | 401 | `unauthorized` |
| Revoked key | 403 | `forbidden` |
| Expired key | 403 | `forbidden` |
| User deactivated | 403 | `forbidden` |
| Key lacks required scope | 403 | `forbidden` |

`WWW-Authenticate: ApiKey` is returned for authentication failures.

### 2.2 Registration and login

`POST /auth/register` (no key required)

```json
{
  "email": "user@example.com",
  "password": "at-least-8-chars",
  "full_name": "optional",
  "organization": "optional"
}
```

- `password`: 8-128 characters. Stored with Argon2id.
- Returns **201** with `LoginResponse`.
- Default key scopes are **`["predict"]`** only.

`POST /auth/login` (no key required)

```json
{ "email": "user@example.com", "password": "..." }
```

- Returns **200** with `LoginResponse` and a newly created session API key (`scopes: ["predict"]`).
- Failed logins are rate-limited/locked out: default 5 failures per email + client identity within 300 seconds → 429 with `Retry-After`.
- Wrong credentials → 401; deactivated account → 403.

`LoginResponse` shape:

```json
{
  "user": {
    "id": "uuid",
    "email": "user@example.com",
    "full_name": "string",
    "organization": "string",
    "role": "user",
    "is_active": true,
    "created_at": "ISO-8601"
  },
  "api_key": {
    "api_key": "<raw key - shown only once>",
    "key_prefix": "cs_xxxxxxxx",
    "name": "Default API Key",
    "scopes": ["predict"],
    "expires_at": null,
    "created_at": "ISO-8601"
  }
}
```

### 2.3 API key management

All routes below require a valid API key (`X-API-Key`); no extra scope is required to manage your own keys.

| Method | Path | Body | Result |
|---|---|---|---|
| POST | `/auth/api-keys` | `{ "name": "string", "scopes": [...], "expires_in_days": 1-365? }` | 200, `ApiKeyResponse` with raw `api_key` once |
| GET | `/auth/api-keys` | - | 200, list of `ApiKeyResponse`; `api_key` is `"***hidden***"` |
| DELETE | `/auth/api-keys/{key_prefix}` | - | 200 revoke; 404 if not found/already revoked |
| POST | `/auth/logout` | - | Revokes only the key used for this request |
| GET | `/auth/me` | - | 200 `UserResponse` |
| DELETE | `/auth/me` | - | 202, deactivates account and schedules cleanup; `user_id`, `status: "deletion_pending"`, `cleanup_job_ids`, `message` |

`ApiKeyCreateRequest` rules:

- `name`: required, 1-255 characters.
- `scopes`: optional; **defaults to `["predict"]`** when omitted.
- Supported scopes (exact strings):
  - `predict`
  - `validate`
  - `explain`
  - `documents:read`
  - `documents:write`
  - `reviews:read`
  - `reviews:write`
- Unsupported scopes → **422** `validation_error` with `details[0].field == "scopes"` and message naming the unsupported values and the supported set.
- Duplicate scopes are removed while preserving request order.
- Explicit `"scopes": []` is accepted and persists as `[]`; such a key can authenticate as a user but cannot call any scope-protected route (403 for every protected action). This is intentional least privilege.

### 2.4 Route-to-scope matrix

| Route | Required scope(s) |
|---|---|
| `POST /predict` | `predict`; additionally `documents:read` when `document_ids` is non-empty |
| `POST /documents/upload` | `documents:write` |
| `GET /documents` | `documents:read` |
| `GET /documents/{document_id}` | `documents:read` |
| `GET /documents/{document_id}/chunks` | `documents:read` |
| `POST /documents/{document_id}/reindex` | `documents:write` |
| `DELETE /documents/{document_id}` | `documents:write` |
| `GET /predictions` | `reviews:read` |
| `GET /predictions/{run_id}` | `reviews:read` |
| `GET /predictions/{run_id}/{prediction_id}` | `reviews:read` |
| `POST /feedback` | `reviews:write` |
| `GET /feedback/{run_id}` | `reviews:read` |
| `/auth/*` (authenticated endpoints) | Valid API key only (any scope, including `[]`) |

**Recommended key for the complete frontend experience:** create a dedicated key with

```json
["predict", "documents:read", "documents:write", "reviews:read", "reviews:write"]
```

Registration/login keys are deliberately `predict`-only; the frontend should create a supplemental key through `POST /auth/api-keys` for document, history, and feedback features.

---

## 3. Error envelope and request correlation

Every non-2xx API response uses this envelope, except health/readiness endpoints which intentionally return their own readiness payloads (including 503):

```json
{
  "error": {
    "code": "machine_readable_code",
    "message": "Human readable, sanitized message",
    "details": null,
    "request_id": "correlation-id",
    "workflow_run_id": null
  }
}
```

- `request_id` matches the `X-Request-ID` response header. Clients may send `X-Request-ID` (`^[A-Za-z0-9._:-]{1,128}$`); otherwise the server generates one. Every response, success or error, carries `X-Request-ID`.
- `workflow_run_id` is populated when the error relates to a known workflow run.
- `details` is `null`, an object, or a list. Validation errors use `{"field": "...", "message": "...", "type": "..."}` entries.
- Internal exception text and credentials are never exposed. Unhandled exceptions become 500 `internal_error`.

Default status-to-code mapping:

| HTTP | `error.code` |
|---|---|
| 400 | `bad_request` |
| 401 | `unauthorized` |
| 403 | `forbidden` |
| 404 | `not_found` |
| 405 | `method_not_allowed` |
| 406 | `not_acceptable` |
| 408 | `request_timeout` |
| 409 | `conflict` |
| 410 | `gone` |
| 413 | `payload_too_large` |
| 415 | `unsupported_media_type` |
| 422 | `validation_error` |
| 429 | `rate_limited` |
| 500 | `internal_error` |
| 501 | `not_implemented` |
| 502 | `bad_gateway` |
| 503 | `service_unavailable` |
| 504 | `request_timeout` |

Explicit custom codes currently used:

| HTTP | `error.code` | Situation |
|---|---|---|
| 400 | `invalid_idempotency_key` | Empty or >255-character `Idempotency-Key` header |
| 400 | `invalid_smiles` | Feedback `correct` correction is not a valid SMILES |
| 409 | `idempotency_key_conflict` | Same user + key reused with different request payload within 24h |
| 409 | `idempotency_request_in_progress` | Same user + key with identical payload is still being processed |
| 500 | `internal_error` | Unexpected server failure |

Rate-limited responses include `Retry-After` in seconds.

---

## 4. Prediction API

### 4.1 `POST /predict`

Headers:

```http
X-API-Key: <key with predict scope>
Content-Type: application/json
Idempotency-Key: <optional, 1-255 chars, unique per logical request>
```

Rate limit: `PREDICT_RATE_LIMIT_PER_MINUTE` (default 60) per client identity per minute. Concurrent workflow execution is capped per worker by `MAX_CONCURRENT_PREDICTIONS` (default 8).

Request body (`PredictionRequest`):

```json
{
  "reactants": "CCO",
  "mechanism": "Oxidation",
  "conditions": { "temperature": "25 C" },
  "document_ids": ["<db_document_id uuid>"],
  "pdf_context": [],
  "metadata": {}
}
```

| Field | Type | Required | Notes |
|---|---|---|---|
| `reactants` | string | Yes | Reaction SMILES. Invalid chemistry is handled by the workflow and reported in `warnings` / failed prediction semantics, not as a schema error. |
| `mechanism` | string or null | No | Optional and advisory. Never required or inferred. When omitted/null, mechanism verification is reported as not applicable rather than a failure, and does not trigger retries. When supplied, the existing >= 0.50 mechanism threshold applies. |
| `conditions` | object | No | Default `{}`. |
| `document_ids` | string[] | No | Default `[]`. Each must be a `db_document_id` UUID returned by `/documents/upload`, owned by the caller, active, and fully indexed. Requires `documents:read` on the key. |
| `pdf_context` | string[] | No | Deprecated legacy server-path input. Disabled by default (`ALLOW_LEGACY_PDF_CONTEXT=false`) → 403 if non-empty. Use upload + `document_ids` instead. |
| `metadata` | object | No | Default `{}`. Included in the canonical hash used by idempotency. |

`user_id` is not accepted from the client; it is derived from the API key.

Document resolution errors for `document_ids`:

- Invalid UUID string → 400 `bad_request`
- Unknown, not owned, or deleted document → 404 `not_found`
- Document pending deletion or index not ready → 409 `conflict`

### 4.2 Success response (HTTP 200)

Response model `PredictionResponse`:

```json
{
  "success": true,
  "prediction": "CC=O",
  "confidence": 0.92,
  "mechanism": "Oxidation",
  "explanation": "string or null",
  "verification": {
    "status": "verified",
    "results": { "...": "..." },
    "scores": { "...": "..." }
  },
  "metadata": {
    "workflow_run_id": "uuid",
    "document_ids": ["<document checksum>"],
    "ingestion_results": [ "...": "..." ],
    "retrieved_context": [],
    "product_ranking": "...",
    "product_ranking_version": "...",
    "product_ranking_method": "...",
    "original_prediction": "...",
    "selected_candidate": "...",
    "selection_metadata": "...",
    "verification_metadata": "...",
    "verification_status": "...",
    "mechanism_inference": "...",
    "confidence_assessment": "..."
  },
  "warnings": []
}
```

- `confidence` may be `null`; the backend does not fabricate a confidence value when none was assessed.
- `metadata` is additive: existing model metadata fields are preserved and workflow/ranking/verification fields are added.
- `metadata.document_ids` are document checksums for legacy compatibility; `metadata.ingestion_results[].db_document_id` contains the UUIDs.
- Candidate ranking/selection and ReactionT5v2 adapter payload/weights are unchanged by the integration fixes; ranking and verification details are surfaced additively in `metadata`.

### 4.3 Failed prediction outcome (HTTP 200, `success: false`)

Workflow-level failures that complete the request with a failure state (for example model timeout, connection failure, or invalid reaction input) return HTTP **200** with `success: false`, `prediction: null`, and explanatory `warnings` / verification data. They are **not** error-envelope responses.

Failed outcomes are **never cached** by idempotency; see below.

Unexpected uncaught workflow/server exceptions return the standard error envelope (typically 500 `internal_error`) and also release the idempotency reservation.

### 4.4 Idempotency (`Idempotency-Key`)

- Optional on `POST /predict`. Without the header, every request executes independently.
- Header validation: trimmed value must be non-empty and at most 255 characters; otherwise 400 `invalid_idempotency_key`.
- Scope: per authenticated user + endpoint (`POST /predict`) + key. Two users can use the same key string without colliding.
- Storage: durable PostgreSQL table `idempotency_records` with a unique constraint on `(user_id, endpoint, idempotency_key)` and a 24-hour retention window. Raw payloads and credentials are not stored; only a SHA-256 hash of the canonical request payload and the completed response body/status.
- Canonical request hash includes all request fields (`reactants`, `mechanism`, `conditions`, `document_ids`, `pdf_context`, `metadata`), so changed metadata or document IDs counts as a different payload.

Behavior:

| Situation | Result |
|---|---|
| First request with a key | Reserves the key atomically (`processing`), executes workflow. |
| Completed response (`success == true`) replayed with identical payload within 24h | Stored HTTP status (200) and body returned without re-execution; response includes header `Idempotency-Replayed: true`. |
| Identical payload arrives while first request is still processing (same or different worker) | **409** `idempotency_request_in_progress`; client should retry later or replay after completion. |
| Same key + different payload within 24h | **409** `idempotency_key_conflict`. |
| Request fails with a workflow exception | Reservation is released; error envelope returned; retry with same key executes again. |
| Request returns `success: false` (model timeout, invalid reaction, etc.) | Reservation is released; failed response is returned to caller but not cached; retry with same key executes again. |
| Key older than 24h | Treated as expired and atomically reclaimed/reprocessed as a new request. |

Replay response uses the stored body and `Idempotency-Replayed: true`; it does not re-run the model and does not create a new workflow run.

Expired rows are reclaimed lazily when the same key is reused. In addition, the cleanup worker invokes `DatabaseService.purge_expired_idempotency_records()` at most once per `IDEMPOTENCY_PURGE_INTERVAL_SECONDS` (default 3600; `0` disables bulk purging) to bound table growth.

---

## 5. Prediction history routes

All require scope `reviews:read` and are scoped to the authenticated user. Inaccessible or cross-user resources return **404** (not 403).

### 5.1 `GET /predictions?limit=20&offset=0`

- `limit`: 1-100 (default 20); `offset`: >= 0 (default 0).
- Newest first.

Response `PredictionListResponse`:

```json
{
  "items": [
    {
      "id": "uuid",
      "workflow_run_id": "uuid",
      "attempt_no": 1,
      "prediction": "CC=O",
      "confidence": 0.92,
      "prediction_mechanism": "Oxidation",
      "verification_status": "verified",
      "model_name": "reactiont5v2",
      "model_version": "1.0",
      "created_at": "ISO-8601"
    }
  ],
  "total": 1,
  "limit": 20,
  "offset": 0
}
```

### 5.2 `GET /predictions/{run_id}`

- Returns `list[PredictionSummary]` (all stored prediction attempts for the run, matching the summary fields above).
- Invalid UUID → 400 `bad_request`.
- Unknown run or run owned by another user → 404 `not_found`.

### 5.3 `GET /predictions/{run_id}/{prediction_id}`

- Returns `PredictionDetail`, a superset of `PredictionSummary`:

```json
{
  "id": "uuid",
  "workflow_run_id": "uuid",
  "attempt_no": 1,
  "prediction": "CC=O",
  "confidence": 0.92,
  "prediction_mechanism": "Oxidation",
  "verification_status": "verified",
  "model_name": "reactiont5v2",
  "model_version": "1.0",
  "created_at": "ISO-8601",
  "prediction_metadata": {},
  "validation_results": {},
  "validation_score": 0.9,
  "warnings": [],
  "completed_at": "ISO-8601 or null"
}
```

- Invalid run or prediction UUID → 400 `bad_request`.
- Unknown run not owned by caller, or prediction not belonging to that run → 404 `not_found`.

---

## 6. Document routes and identifiers

### 6.1 Identifier rules (important)

The upload response preserves legacy naming and can be confusing:

- `document_id` in `POST /documents/upload` is the **content checksum** (legacy contract).
- `db_document_id` in `POST /documents/upload` is the **database UUID** and is the authorization/retrieval identifier.
- Use **`db_document_id`** for:
  - `GET /documents/{document_id}`
  - `GET /documents/{document_id}/chunks`
  - `POST /documents/{document_id}/reindex`
  - `DELETE /documents/{document_id}`
  - `POST /predict` → `document_ids`
- In list/detail/chunk/delete/reindex responses, `document_id` is the database UUID.
- All document resources are user-scoped; cross-user access returns **404**.

### 6.2 `POST /documents/upload`

- Requires `documents:write`.
- `multipart/form-data` with field `file` (PDF).
- Filename must end with `.pdf`; content type must be `application/pdf` or `application/octet-stream`; file must start with `%PDF-`.
- Size limit: `MAX_PDF_UPLOAD_BYTES` (default 20 MB) → 413 if exceeded.
- Per-user quotas: `MAX_DOCUMENTS_PER_USER` (default 500 → 429 when reached), `MAX_USER_STORAGE_BYTES` (default 2 GB → 413 if exceeded).
- Upload rate limit: `UPLOAD_RATE_LIMIT_PER_MINUTE` (default 20/min per identity) → 429 with `Retry-After`.
- Other errors: 415 not a PDF, 400 empty file, 422 ingestion failed, 502 ingestion returned no ID, 500 ingestion exception.

Response **201** (`DocumentUploadResponse`):

```json
{
  "document_id": "<checksum>",
  "db_document_id": "<uuid>",
  "checksum": "<checksum>",
  "filename": "paper.pdf",
  "size_bytes": 12345,
  "total_pages": 10,
  "chunks_created": 42,
  "status": "completed",
  "ingestion_status": "completed",
  "indexing_status": "indexed",
  "indexing_version": "string or null",
  "reused": false,
  "repaired": false
}
```

Uploading identical content may return `reused: true` with an existing live document's identifiers.

### 6.3 `GET /documents?limit=50&offset=0&status=&ingestion_status=`

- Requires `documents:read`.
- `limit`: 1-200 (default 50); `offset`: >= 0.
- `status` filters document status; `ingestion_status` filters ingestion state.

Response (`DocumentListResponse`):

```json
{
  "items": [
    {
      "document_id": "uuid",
      "filename": "paper.pdf",
      "checksum": "sha256",
      "file_size_bytes": 12345,
      "total_pages": 10,
      "chunk_count": 42,
      "ingestion_status": "completed",
      "indexing_status": "indexed",
      "indexing_version": "string or null",
      "deletion_status": "active",
      "created_at": "ISO-8601",
      "updated_at": "ISO-8601"
    }
  ],
  "total": 1,
  "limit": 50,
  "offset": 0
}
```

### 6.4 `GET /documents/{document_id}`

- Requires `documents:read`.
- Returns `DocumentDetailResponse`: all `DocumentListItem` fields plus `embedding_model`, `embedding_dimension`, and `index_counts` (`dict[str, int]`).
- Unknown, deleted, or other-user document → 404.

### 6.5 `GET /documents/{document_id}/chunks?limit=50&offset=0`

- Requires `documents:read`.
- `limit`: 1-200; `offset`: >= 0.
- Unknown/other-user document → 404.

Response (`ChunkListResponse`):

```json
{
  "document_id": "uuid",
  "indexing_version": "string or null",
  "items": [
    {
      "chunk_id": "string",
      "chunk_index": 0,
      "page_number": 1,
      "section_heading": "string or null",
      "content_hash": "string",
      "token_count": 120,
      "text": "chunk text"
    }
  ],
  "total": 1,
  "limit": 50,
  "offset": 0
}
```

### 6.6 `POST /documents/{document_id}/reindex`

- Requires `documents:write`.
- Re-ingests/re-indexes the stored file for the owner.
- Returns 200 `DocumentUploadResponse` (as above, with `document_id` and `db_document_id` both the document UUID).
- Missing/not-owned → 404; stored path invalid or file missing or reindex failure → 409.

### 6.7 `DELETE /documents/{document_id}`

- Requires `documents:write`.
- Returns **202** (`DeletionResponse`):

```json
{
  "document_id": "uuid",
  "deletion_status": "pending",
  "cleanup_job_id": "uuid or null",
  "message": "Deletion scheduled. Document is excluded from retrieval immediately; cleanup runs asynchronously."
}
```

- Missing/not-owned → 404.
- Deletion is scheduled; the document is excluded from retrieval immediately and physical cleanup runs asynchronously via the cleanup worker/background task.

---

## 7. Feedback routes

Feedback is an audit record only: it does **not** overwrite the stored prediction, trigger retraining, or re-run inference. All routes are user-scoped; cross-user or missing resources return **404**.

### 7.1 `POST /feedback`

- Requires `reviews:write`.
- Returns **201** `FeedbackResponse`.

Request (`FeedbackCreate`):

```json
{
  "run_id": "workflow-run-uuid",
  "prediction_id": "optional-prediction-uuid",
  "decision": "accept | reject | correct",
  "comment": "optional",
  "edited_fields": { "prediction": "CC=O" }
}
```

Rules:

- `run_id` must be a valid UUID string belonging to the caller; invalid format → 400 `bad_request`; missing/not owned → 404 `not_found`.
- `prediction_id` optional; if supplied must be a valid UUID belonging to the same run; otherwise 400/404.
- Decision mapping stored in the database:
  - `accept` → `approve`
  - `reject` → `reject`
  - `correct` → `modify`
- Any other `decision` → 400 `bad_request`.
- For `correct`:
  - `edited_fields.prediction` is required; missing → 400 `bad_request`.
  - It must be a valid SMILES string; RDKit canonicalizes it before storage.
  - Non-string or invalid SMILES → 400 `error.code == "invalid_smiles"` with `details: { "field": "edited_fields.prediction", "errors": [...] }`.
- `payload_snapshot` is captured server-side from the referenced (or latest) prediction for audit.

Response (`FeedbackResponse`):

```json
{
  "id": "uuid",
  "workflow_run_id": "uuid",
  "prediction_id": "uuid or null",
  "reviewer_id": "uuid or null",
  "mode": "post_prediction",
  "decision": "approve | reject | modify",
  "comment": "string or null",
  "edited_fields": {},
  "payload_snapshot": {},
  "created_at": "ISO-8601",
  "resolved_at": "ISO-8601 or null"
}
```

Note: `decision` in the response is the stored database value (`approve` / `reject` / `modify`), not the client input (`accept` / `reject` / `correct`).

### 7.2 `GET /feedback/{run_id}`

- Requires `reviews:read`.
- Returns `list[FeedbackResponse]` for the run, oldest first.
- Invalid UUID → 400; unknown/not owned run → 404.

---

## 8. Health endpoints

Unauthenticated. These return service-specific readiness payloads (not the error envelope), including on 503.

| Route | Purpose |
|---|---|
| `GET /` | `{"message": "Chem Process Studio API Running"}` |
| `GET /health/live` | Process liveness; never touches DB or model. `{"status":"ok","api":"available"}` |
| `GET /health` | Readiness: 200 only when PostgreSQL and prediction model are available; otherwise 503 with `status: "degraded"`, `api`, `database`, `model`. Uses model `GET /health` only, never runs inference. |
| `GET /health/db` | PostgreSQL, pgvector, HNSW, table readiness details |
| `GET /health/worker` | Cleanup worker health/progress |
| `GET /health/embedding` | Embedding provider health |
| `GET /health/storage` | Upload storage health |
| `GET /health/rate-limit` | Active limiter backend (`redis`/`memory`), health, failure mode |
| `GET /health/metrics` | Process-local counters and latency summaries |

---

## 9. CORS

Configured by `CORS_ORIGINS` (comma-separated list; `*` is filtered out and never allowed).

- Default origins: `http://localhost:8501,http://127.0.0.1:8501`.
- Unconfigured origins are rejected (preflight returns 400 without `Access-Control-Allow-Origin`).
- `allow_credentials`: **false** (do not send cookies; use `X-API-Key`).
- Allowed methods: `GET`, `POST`, `DELETE`, `OPTIONS`.
- Allowed request headers: `X-API-Key`, `Content-Type`, `Accept`, `Origin`, `X-Request-ID`, `Idempotency-Key`.
- Exposed response headers: `X-Request-ID`, `Idempotency-Replayed`.
- Preflight max age: 600 seconds.

When deploying the frontend on another origin, add that exact scheme+host+port to `CORS_ORIGINS`.

---

## 10. Timeouts, limits, and request protection

| Control | Default | Env var | Behavior |
|---|---|---|---|
| ASGI request timeout | 120 s | `REQUEST_TIMEOUT_SECONDS` | 504 `{error.code: "request_timeout"}` |
| ReactionT5v2 call timeout | 60 s | `REACTION_T5V2_TIMEOUT` | Structured prediction failure (`success: false`) / adapter timeout error |
| LLM timeout / retries | 20 s / 1 | `LLM_TIMEOUT_SECONDS`, `LLM_MAX_RETRIES` | Provider failover |
| Predict rate limit | 60/min per client identity | `PREDICT_RATE_LIMIT_PER_MINUTE` | 429 + `Retry-After` |
| Upload rate limit | 20/min per client identity | `UPLOAD_RATE_LIMIT_PER_MINUTE` | 429 + `Retry-After` |
| Login lockout | 5 failures / 300 s | `LOGIN_MAX_ATTEMPTS`, `LOGIN_LOCKOUT_SECONDS` | 429 + `Retry-After` |
| Concurrent predictions | 8 per worker | `MAX_CONCURRENT_PREDICTIONS` | Bounds worker execution |
| DB pool timeout | 30 s | `DB_POOL_TIMEOUT_SECONDS` | Connection acquisition timeout |

Client identity for rate limiting uses the first `X-Forwarded-For` address when present, otherwise the socket peer address. Deploy behind a trusted proxy that overwrites/validates `X-Forwarded-For`; otherwise clients can spoof the header to evade per-IP limits. Note that audit records also derive client IP from this header.

Retry behavior (server-side): `MAX_PREDICTOR_RETRIES` (3), `MAX_RETRIEVER_RETRIES` (2), `MAX_VERIFIER_RETRIES` (2), `MAX_WORKFLOW_RETRIES` (5). Mechanism validation is not part of product verification; `mechanism_validation` and `mechanism_score` are retained as `null` compatibility fields, and deterministic mechanism inference is advisory only.

---

## 11. Environment variables

Secrets and environment-specific values should come from the deployment platform's secret manager; `.env.example` documents the full set.

### Core
| Variable | Default | Notes |
|---|---|---|
| `ENVIRONMENT` | `development` | `development`, `staging`, `production` |
| `DATABASE_URL` | `postgresql+psycopg://chemstudio:chemstudio_dev@localhost:5432/chem_process_studio` | PostgreSQL + pgvector; also read by Alembic |
| `REDIS_URL` | empty | Shared rate limiter/login lockout when set |
| `RATE_LIMIT_BACKEND` | `auto` | `auto`, `redis`, `memory` |
| `RATE_LIMIT_REDIS_FAILURE_MODE` | `fallback` | `fallback` (local enforcement on Redis error) or `closed` (503) |
| `RATE_LIMIT_REDIS_PREFIX` | `chemstudio:ratelimit` | Redis key prefix |

### Prediction / LLM
| Variable | Default | Notes |
|---|---|---|
| `REACTION_T5V2_ENDPOINT` | empty | Explicit base URL of ReactionT5v2 service; no legacy fallback |
| `REACTION_T5V2_TIMEOUT` | `60` | Seconds |
| `REACTION_T5V2_NUM_BEAMS` | `5` | |
| `REACTION_T5V2_NUM_RETURN_SEQUENCES` | `5` | |
| `MISTRAL_API_KEY`, `MISTRAL_MODEL`, `MISTRAL_BASE_URL` | example placeholders | Primary LLM |
| `NEMOTRON_API_KEY`, `NEMOTRON_MODEL`, `NEMOTRON_BASE_URL` | example placeholders | Fallback LLM |
| `MODEL` | `nvidia/nemotron-3-ultra-550b-a55b` | Compatibility field |
| `LLM_TIMEOUT_SECONDS` | `20` | |
| `LLM_MAX_RETRIES` | `1` | |
| `REQUIRE_LLM_API_KEYS` | `0` | Set to `1` in production to refuse startup without a usable provider key |
| `MODEL_ENDPOINT` | empty | Deprecated legacy predictor; only honored when explicitly set and ReactionT5v2 endpoint empty; retired Modal hosts ignored |

### Embeddings / retrieval / storage
| Variable | Default | Notes |
|---|---|---|
| `EMBEDDING_PROVIDER` | `fastembed` | `fastembed` production; `deterministic` only for tests/offline CI |
| `EMBEDDING_MODEL` | `BAAI/bge-small-en-v1.5` | |
| `EMBEDDING_MODEL_REVISION` | `bge-small-en-v1.5-v1` | Changing stages an index rebuild |
| `EMBEDDING_DIMENSION` | `384` | Must match model and DB column |
| `CHROMA_COLLECTION_NAME` | `chemistry_literature_bge_small` | |
| `CHROMA_PERSIST_DIRECTORY` | `database/chroma` | |
| `BM25_INDEX_PATH` | `database/bm25_index.json` | |
| `UPLOAD_DIRECTORY` / `CHEMSTUDIO_UPLOAD_DIRECTORY` | `database/uploads` | Route/services read `CHEMSTUDIO_UPLOAD_DIRECTORY` override |
| `MAX_PDF_UPLOAD_BYTES` | `20971520` (20 MB) | |
| `MAX_DOCUMENTS_PER_USER` | `500` | |
| `MAX_USER_STORAGE_BYTES` | `2147483648` (2 GB) | |
| `ALLOW_LEGACY_PDF_CONTEXT` | `false` | Keep false in production |
| `LEGACY_PDF_CONTEXT_MAX_FILES` | `10` | |
| `PDF_CONTEXT_ALLOWED_ROOTS` | `.` | OS-path-separator list; only relevant if legacy enabled |

### API, CORS, protection, pooling
| Variable | Default | Notes |
|---|---|---|
| `CORS_ORIGINS` | `http://localhost:8501,http://127.0.0.1:8501` | Comma-separated exact origins; never `*` |
| `CHEMSTUDIO_HOST` / `CHEMSTUDIO_PORT` | `127.0.0.1` / `8000` | `python -m api`; container sets host `0.0.0.0` |
| `UPLOAD_RATE_LIMIT_PER_MINUTE` | `20` | |
| `PREDICT_RATE_LIMIT_PER_MINUTE` | `60` | |
| `LOGIN_MAX_ATTEMPTS` | `5` | |
| `LOGIN_LOCKOUT_SECONDS` | `300` | |
| `MAX_CONCURRENT_PREDICTIONS` | `8` | |
| `REQUEST_TIMEOUT_SECONDS` | `120` | |
| `MAX_PREDICTOR_RETRIES` | `3` | |
| `MAX_RETRIEVER_RETRIES` | `2` | |
| `MAX_VERIFIER_RETRIES` | `2` | |
| `MAX_WORKFLOW_RETRIES` | `5` | |
| `MIN_CONFIDENCE` | `0.60` | |
| `TOP_K` | `5` | |
| `MMR_K` | `10` | |
| `DB_POOL_SIZE` | `10` | |
| `DB_MAX_OVERFLOW` | `20` | |
| `DB_POOL_TIMEOUT_SECONDS` | `30` | |
| `DB_POOL_RECYCLE_SECONDS` | `1800` | |

### Cleanup worker / index retention / observability
| Variable | Default | Notes |
|---|---|---|
| `CLEANUP_WORKER_ENABLED` | `true` | Disable if running `scripts/run_cleanup_worker.py` separately |
| `CLEANUP_WORKER_POLL_SECONDS` | `5` | |
| `CLEANUP_WORKER_BATCH_SIZE` | `10` | |
| `CLEANUP_WORKER_LEASE_SECONDS` | `300` | |
| `CLEANUP_WORKER_HEALTH_STALE_SECONDS` | `60` | |
| `CLEANUP_MAX_RETRIES` | `10` | |
| `CLEANUP_RETRY_DELAY_SECONDS` | `60` | |
| `CLEANUP_RETRY_MAX_DELAY_SECONDS` | `3600` | |
| `IDEMPOTENCY_PURGE_INTERVAL_SECONDS` | `3600` | Cleanup worker purges expired idempotency rows at most once per interval; `0` disables bulk purge (lazy expiry still applies) |
| `INDEX_RETENTION_MIN_AGE_DAYS` | `7` | |
| `INDEX_RETENTION_KEEP_VERSIONS` | `0` | |
| `INDEX_RETENTION_BATCH_SIZE` | `100` | |
| `LOG_LEVEL` | `INFO` | |
| `LOG_FORMAT` | `json` | `text` for human-readable local logs |
| `HEALTH_STORAGE_CACHE_SECONDS` | `60` | |

---

## 12. Database migrations and deployment requirements

### 12.1 Migrations

- Alembic configuration: `alembic.ini`; `alembic/env.py` reads `DATABASE_URL` when set, otherwise the URL in `alembic.ini`.
- Current head: **`0002_idempotency_records`** (revises `0001_document_pgvector`).
- `0002_idempotency_records` creates `idempotency_records` and indexes:
  - `uq_idempotency_user_endpoint_key` (unique `(user_id, endpoint, idempotency_key)`)
  - `idx_idempotency_user_endpoint`
  - `idx_idempotency_expires_at`

Deployment sequence:

```bash
export DATABASE_URL=postgresql+psycopg://<user>:<pass>@<host>:5432/<db>
alembic upgrade head
alembic current   # expect: 0002_idempotency_records (head)
alembic check     # expect: No new upgrade operations detected
```

- Target database must have the `pgvector` extension available (use a pgvector-enabled PostgreSQL image or install the extension).
- Existing databases created before Alembic tracking may need the baseline `alembic stamp` procedure described in the repository README before applying later revisions; do not let Alembic downgrade a populated database.
- `0002` is additive and reversible (`alembic downgrade 0001_document_pgvector` drops the idempotency table). Back up the database before migrating.

### 12.2 Required infrastructure

1. **PostgreSQL + pgvector** reachable from the API and migration job; pool sizing configured. `/health/db` and `/health` expose readiness.
2. **ReactionT5v2 model service** reachable at `REACTION_T5V2_ENDPOINT`, with at least the forward model loaded. Backend `/health` performs only the model's `GET /health` and returns 503 until available. Model weights/adapter configuration are unchanged by this integration work.
3. **LLM provider keys** (Mistral/Nemotron) configured, or explicit startup failure with `REQUIRE_LLM_API_KEYS=1`.
4. **Redis** for multi-worker shared rate limiting and login lockout (`REDIS_URL`). Without Redis, the limiter is per-process and not shared across workers. Choose `RATE_LIMIT_REDIS_FAILURE_MODE` deliberately: `fallback` preserves local protection during outages; `closed` fails closed with 503.
5. **Persistent, shared upload storage** mounted at `CHEMSTUDIO_UPLOAD_DIRECTORY` (container default `/app/database/uploads`). Uploads must survive restarts and be visible to all API/worker replicas that process documents.
6. **Cleanup worker**: enabled inside API processes by default; for a dedicated process disable in API (`CLEANUP_WORKER_ENABLED=false`) and run `python scripts/run_cleanup_worker.py`. Worker health is at `/health/worker`.
7. **Idempotency retention maintenance**: lazy expiration is enforced on key reuse, and the cleanup worker automatically invokes `DatabaseService.purge_expired_idempotency_records()` at most once per `IDEMPOTENCY_PURGE_INTERVAL_SECONDS` (default 3600; set `0` to disable). Keep the cleanup worker running to bound table growth; worker health/purge count is exposed via `/health/worker`.
8. **TLS termination** at the ingress/load balancer. The API itself serves plain HTTP; never expose it without HTTPS.
9. **CORS origins** set to the exact production frontend origin(s).
10. **Proxy header hygiene**: terminate at a trusted reverse proxy that sets/validates `X-Forwarded-For`, since rate limiting and audit client IP use its first address.

### 12.3 Container notes

- `Dockerfile` builds a CPU Python 3.12 image, runs as non-root user `chemstudio`, exposes port 8000, starts `python -m api`, and health-checks `/health/live`.
- Use `GET /health` as the platform readiness probe (it checks PostgreSQL and the model service); `/health/live` is process liveness only.
- Local database/Redis stack is defined in `database/docker-compose.yml` (`pgvector/pgvector:pg15`, `redis:7-alpine`).

---

## 13. Frontend integration flow (recommended)

1. User registers or logs in → store the returned raw `api_key` (scopes `["predict"]`).
2. Create a frontend capability key via `POST /auth/api-keys` with:
   `["predict", "documents:read", "documents:write", "reviews:read", "reviews:write"]`; store/replace the raw key shown once.
3. Upload PDFs via `POST /documents/upload`; keep the returned `db_document_id` and use it for preview/chunks/delete/reindex and for prediction `document_ids`.
4. Call `POST /predict` with `X-API-Key`, optional `Idempotency-Key` (for example a client-generated UUID per user submission), and `document_ids`. Keep the `Idempotency-Key` stable when retrying the same logical submission.
   - On 409 `idempotency_request_in_progress`, wait briefly and retry the same request with the same key.
   - On 200 with `success: true`, read `metadata.workflow_run_id` and optionally replay-safe response.
   - On 200 with `success: false`, show `warnings`; do not treat as cached — retrying with the same key will re-run.
   - On non-2xx, render `error.message` / `error.code` and surface `request_id` for support.
5. Load history via `GET /predictions` and per-run detail via `GET /predictions/{run_id}` / `GET /predictions/{run_id}/{prediction_id}` using `reviews:read`.
6. Submit feedback via `POST /feedback` using `reviews:write`; for corrections send `decision: "correct"` and `edited_fields: {"prediction": "<valid SMILES>"}`. Read feedback via `GET /feedback/{run_id}`.
7. On auth failures: 401 → re-authenticate; 403 → check key scopes/expiry/revocation; 404 on owned resources → resource missing or not owned (cross-user resources intentionally return 404).

### Quick request examples

Register:

```bash
curl -X POST http://127.0.0.1:8000/auth/register \
  -H "Content-Type: application/json" \
  -d '{"email":"user@example.com","password":"SecurePass123!"}'
```

Create frontend key:

```bash
curl -X POST http://127.0.0.1:8000/auth/api-keys \
  -H "X-API-Key: $RAW_KEY" \
  -H "Content-Type: application/json" \
  -d '{"name":"frontend","scopes":["predict","documents:read","documents:write","reviews:read","reviews:write"]}'
```

Upload PDF:

```bash
curl -X POST http://127.0.0.1:8000/documents/upload \
  -H "X-API-Key: $FRONTEND_KEY" \
  -F "file=@paper.pdf;type=application/pdf"
```

Predict with idempotency and document context:

```bash
curl -X POST http://127.0.0.1:8000/predict \
  -H "X-API-Key: $FRONTEND_KEY" \
  -H "Idempotency-Key: 5b0c0c8e-8f6b-4a7e-9d1e-3f1a2b3c4d5e" \
  -H "Content-Type: application/json" \
  -d '{"reactants":"CCO","mechanism":null,"conditions":{},"document_ids":["<db_document_id>"]}'
```

Feedback correction:

```bash
curl -X POST http://127.0.0.1:8000/feedback \
  -H "X-API-Key: $FRONTEND_KEY" \
  -H "Content-Type: application/json" \
  -d '{"run_id":"<run_id>","decision":"correct","comment":"correct product","edited_fields":{"prediction":"CC=O"}}'
```

---

## 14. Contract verification references

- Backend integration contract verification commands and results are recorded in `docs/production_readiness/FINAL_BACKEND_VERIFICATION_REPORT.md`.
- Automated coverage lives in `tests/test_api_integration.py`, `tests/test_idempotency.py`, `tests/test_optional_mechanism_advisory.py`, `tests/test_documents_api.py`, `tests/test_document_index_v2.py`, `tests/test_feedback_api.py`, `tests/test_golden_pdf_e2e.py`, `tests/test_request_protection.py`, `tests/test_redis_integration.py`, and `tests/live/`.
