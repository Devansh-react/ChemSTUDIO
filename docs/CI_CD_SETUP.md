# CI/CD Setup

This document describes the GitHub Actions CI/CD configuration for Chem
Process Studio (ChemStudio) backend validation and deployment.

> **Verification status:** The workflow files, Docker build configuration,
> environment documentation check, and post-deployment health-check script are
> validated locally by `tests/test_ci_cd_config.py`, `scripts/validate_env_docs.py`,
> and a local Docker build/run. Do **not** consider a GitHub Actions workflow
> verified until it has run on GitHub and its logs/checks have been reviewed.
> Opt-in live ReactionT5v2 tests are documented below but require an
> operator-provided model service and are never required by PR validation.

## Workflows at a glance

| Workflow | File | Triggers | Purpose |
| --- | --- | --- | --- |
| PR Validation | `.github/workflows/pr-validation.yml` | Pull requests to `main` or `adm`; pushes to `adm` | Unit, integration, API health, and code-quality gates |
| Docker Validation | `.github/workflows/docker-validation.yml` | Pull requests to `main` or `adm`; pushes to `adm` | Build the backend image, validate dependencies/imports/startup/liveness, check env docs and embedded-secret hygiene; never pushes |
| Deploy | `.github/workflows/deploy.yml` | Pushes/merges to `main`; manual `workflow_dispatch` from `main` | Authorize, test, build and push a SHA-tagged image, trigger deployment, and run bounded health checks |
| Legacy CI | `.github/workflows/ci.yml` | Pre-existing configuration | Left in place to preserve existing work; it runs the broader pytest suite with services |

`adm` is the active development branch in this repository. If a different
development branch is introduced later, add it to both `pull_request` and
`push` branch lists in `pr-validation.yml` and `docker-validation.yml`.

All workflows use `permissions: contents: read` at the workflow level,
explicit concurrency controls, and third-party actions pinned to reviewed
major versions (`@vN`). For stricter supply-chain control, replace version
tags with reviewed commit SHAs.

## PR Validation

Workflow name: **PR Validation**.

### Job 1: Unit Tests

- No database or Redis service and no live external APIs.
- Model endpoints (`REACTION_T5V2_ENDPOINT` and `MODEL_ENDPOINT`) are explicitly
  empty; HTTP model/LLM calls are mocked by the tests.
- Covers RDKit tooling, reagent resolution, ReactionT5v2 adapter/predictor
  behavior, prediction workflow/agent logic, PDF/RAG unit helpers, auth/password
  helpers, provider-key validation, request protection, and rate-limit backend
  policy.

### Job 2: Integration Tests

- Provisions `pgvector/pgvector:pg15` (PostgreSQL 15 with pgvector) and
  `redis:7-alpine` service containers with health checks.
- A readiness step waits for `pg_isready`, creates the isolated
  `chem_process_studio_test` database, runs `CREATE EXTENSION IF NOT EXISTS
  vector`, verifies `extversion`, and pings Redis before pytest starts.
- Runs `alembic upgrade head` and `alembic check` against the ephemeral
  `chem_process_studio_ci` service database.
- Runs database model tests, API integration, deployed-model HTTP tests,
  prediction workflow integration, RAG/PDF ingestion and pgvector indexing,
  auth/document API tests, worker/retention tests, health endpoint tests, and
  Redis integration tests (when Redis is provisioned).
- `conftest.py` forces `DATABASE_URL` to `TEST_DATABASE_URL` and refuses to
  reset any test database whose name does not end in `_test`. These are
  throwaway service-container credentials, not production secrets.

### Job 3: API Health Tests

- Provisions only the ephemeral PostgreSQL/pgvector service needed by the
  health endpoint tests.
- Verifies that `api.main:app` imports, then tests startup wiring,
  `/health/live` (API-process liveness), `/health` (application/dependency
  readiness), `/health/db` (database/pgvector/HNSW details), and
  database-unavailable behavior.
- External model health checks are mocked with local stub servers or
  monkeypatches. `REACTION_T5V2_ENDPOINT` and `MODEL_ENDPOINT` are empty in CI
  so no live ReactionT5v2 service is required.

### Job 4: Code Quality

- Python syntax check with `python -m compileall`.
- Critical application import check (`api.main`, `database.models`,
  `agents.supervisor`, prediction tools).
- Dependency consistency with `python -m pip check`.
- Environment documentation check: `python scripts/validate_env_docs.py`
  compares every `Settings` field and required runtime variable in
  `Config/settings.py` with `.env.example`.
- Runs `tests/test_ci_cd_config.py` to validate the workflow/Docker/health
  check configuration.
- Ruff and Black are **not** configured in this repository, so the quality job
  intentionally does not introduce arbitrary lint or formatting rules. If
  Ruff is adopted later, add a repository-level configuration and run it
  consistently in both local development and this job.

### Opt-in live ReactionT5v2 integration tests

`tests/live/test_reaction_t5v2_live.py` exercises an actual ReactionT5v2
service and is intentionally separate from the PR job file lists. Every test
is skipped unless **both** `REACTION_T5V2_LIVE_TEST` is explicitly enabled
(`1`, `true`, `yes`, or `on`) and `REACTION_T5V2_ENDPOINT` points at a running
service. Normal PR validation and deployment tests never set the live flag and
do not require an always-running model.

The live suite covers:

- `GET /health` reachability through the adapter.
- `POST /predict/forward` request compatibility with the confirmed four-key
  payload (`reactant`, `reagent`, `num_beams`, `num_return_sequences`).
- Multiple returned candidates, exact rank/score preservation compared with
  the raw service response, and RDKit-parseable product SMILES.
- Real-socket timeout (`PredictionTimeoutError`) and connection-refused
  (`PredictionConnectionError`) handling returning structured failure
  envelopes.

Run it manually when a live service is available:

```bash
REACTION_T5V2_LIVE_TEST=1 \
REACTION_T5V2_ENDPOINT=https://t5v2.example \
python -m pytest -q tests/live/test_reaction_t5v2_live.py
```

Set `REACTION_T5V2_LIVE_TIMEOUT` (or `REACTION_T5V2_TIMEOUT`) if inference
needs more than the 120-second live-test default.

## Merge protection (branch protection)

Workflows do not modify GitHub repository settings. Configure branch
protection manually for `main` (and the development integration branch if
desired):

1. Open **Settings → Branches → Branch protection rules** (or rulesets).
2. Require a pull request before merging (at least one approval recommended).
3. Require status checks to pass before merging. Select the checks produced by
   the new workflows:
   - **Unit Tests**
   - **Integration Tests**
   - **API Health Tests**
   - **Code Quality**
   - **Backend Docker Build Validation**
4. Require branches to be up to date before merging.
5. Block force pushes and prevent branch deletion.
6. Restrict who can push to `main` if the repository uses direct pushes.
7. Review the status-check list once after the first GitHub-hosted run and
   select the exact check names GitHub reports (names may be prefixed with the
   workflow name, e.g. `PR Validation / Unit Tests`).

The pre-existing `ci.yml` workflow remains available; either keep it as an
additional check or retire it after the new PR Validation workflow has run
successfully on GitHub.

## Required Secrets

Configure deployment credentials as **GitHub Environment secrets** scoped to
the `staging` and `production` environments. Repository-level secrets work for
a simple setup, but environment-scoped secrets keep staging and production
credentials separate.

| Secret | Required by | Purpose |
| --- | --- | --- |
| `REGISTRY_USERNAME` | Deploy | Container registry username |
| `REGISTRY_PASSWORD` | Deploy | Container registry password/token |
| `DEPLOY_WEBHOOK_TOKEN` | Deploy | Bearer token sent to the configured deployment webhook |
| `DEPLOY_DIAGNOSTICS_TOKEN` | Deploy diagnostics (optional) | Bearer token for an optional platform diagnostics/logs endpoint fetched on failure |

PR Validation and Docker Validation jobs do **not** use repository or
environment secrets. Their only credentials are disposable service-container
credentials for local `localhost` PostgreSQL/Redis during the job.

### Application runtime secrets (not in GitHub workflows or the image)

Application secrets are configured on the deployment platform's secret manager
and injected into the running container at deploy time. Never pass them as
Docker build arguments or commit them to the repository:

- `DATABASE_URL` — PostgreSQL + pgvector connection string (use a production
  database user with least privilege; never point CI at this database)
- `MISTRAL_API_KEY`, `NEMOTRON_API_KEY` — LLM provider credentials
- `REDIS_URL` — shared rate-limit/login-lockout Redis, if enabled
- `CORS_ORIGINS` — comma-separated allowed frontend origins (never `*`)
- `REACTION_T5V2_ENDPOINT` — explicit ReactionT5v2 base URL (no retired Modal
  fallback exists)

Recommended production runtime variables: `ENVIRONMENT=production`,
`REQUIRE_LLM_API_KEYS=1`, `CHEMSTUDIO_HOST=0.0.0.0`, `CHEMSTUDIO_PORT=8000`,
`CLEANUP_WORKER_ENABLED`, `ALLOW_LEGACY_PDF_CONTEXT=false`, and an upload path
backed by persistent storage (`UPLOAD_DIRECTORY` and
`CHEMSTUDIO_UPLOAD_DIRECTORY`). See `.env.example` for the complete documented
set; the Docker validation job runs `scripts/validate_env_docs.py` to keep that
file in sync.

### Cloud credentials and AWS OIDC

No AWS deployment resources or AWS workflow steps are used by this
repository today. If AWS deployment or registry integration is added later,
authenticate with GitHub OIDC federation instead of long-lived access keys:
grant `id-token: write` only to the specific deployment job that needs it,
assume a narrowly scoped IAM role via `role-to-assume` from environment
configuration, and let the cloud provider issue short-lived STS credentials.
Never add `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, or other long-lived
cloud keys to GitHub secrets or workflow files.

## Required Variables

Configure these as **GitHub Environment variables** for `staging` and
`production` (or repository variables if both environments share the same
registry):

| Variable | Required by | Example / purpose |
| --- | --- | --- |
| `REGISTRY_HOST` | Deploy build | Registry host only, e.g. `ghcr.io` or `registry.example.com` |
| `IMAGE_NAME` | Deploy build | Image repository/path, e.g. `your-org/chemstudio-backend` |
| `DEPLOY_WEBHOOK_URL` | Deploy | HTTPS endpoint that triggers the target platform rollout |
| `DEPLOY_HEALTH_URL` | Deploy | Public base URL of the deployed API used by health checks (no trailing slash) |
| `DEPLOY_DIAGNOSTICS_URL` | Deploy diagnostics (optional) | Endpoint returning deployment/platform logs for failure capture |

No registry, deployment platform, database URL, API endpoint, or credential is
hardcoded in the workflows. Deployment is provider-agnostic: the webhook
receives a JSON payload and the target platform performs the rollout.

## Local tests

### Start local dependencies

```bash
docker compose -f database/docker-compose.yml up -d
```

Local defaults in `database/docker-compose.yml` are development-only
credentials (`chemstudio` / `chemstudio_dev`) and a local
`chem_process_studio` database. Tests must use the separate `_test` database.

### Run the PR job checks locally

```bash
python -m pip install -r requirements.txt
export EMBEDDING_PROVIDER=deterministic
export CLEANUP_WORKER_ENABLED=false
export REQUIRE_LLM_API_KEYS=0
export REACTION_T5V2_ENDPOINT=
export MODEL_ENDPOINT=

# Unit tests (no database or live APIs needed)
python -m pytest -q \
  tests/test_rdkit_tool.py \
  tests/test_reagent_resolver.py \
  tests/test_reaction_t5v2_adapter.py \
  tests/test_predictor_tool.py \
  tests/test_prediction_pipeline.py \
  tests/test_pipeline_qa.py \
  tests/test_llm_fallback.py \
  tests/test_auth_helpers.py \
  tests/test_provider_keys.py \
  tests/test_phase1_prediction_request.py \
  tests/test_phase1_database_design.py \
  tests/test_retrieval_ingestion.py \
  tests/test_retrieval_evaluation.py \
  tests/test_request_protection.py \
  tests/test_rate_limit_backends.py

# Integration tests (isolated _test database + Redis)
export DATABASE_URL=postgresql+psycopg://chemstudio:chemstudio_dev@localhost:5432/chem_process_studio_ci
export TEST_DATABASE_URL=postgresql+psycopg://chemstudio:chemstudio_dev@localhost:5432/chem_process_studio_test
export REDIS_TEST_URL=redis://127.0.0.1:6379/0
python -m pytest -q \
  database/test_database.py \
  tests/test_api_integration.py \
  tests/test_model_endpoint_integration.py \
  tests/test_prediction_pipeline.py \
  tests/test_retrieval_ingestion.py \
  tests/test_e2e_scenarios.py \
  tests/test_auth.py \
  tests/test_documents_api.py \
  tests/test_pdf_ingestion_persistence.py \
  tests/test_document_index_v2.py \
  tests/test_worker_retention.py \
  tests/test_monitoring_health.py \
  tests/test_redis_integration.py

# API health tests (external model checks mocked)
python -m pytest -q \
  tests/test_api_startup.py \
  tests/test_reaction_t5v2_config_and_health.py \
  tests/test_monitoring_health.py \
  tests/test_model_endpoint_integration.py \
  tests/test_api_integration.py::test_health_endpoint \
  tests/test_api_integration.py::test_health_reports_api_database_and_model_separately \
  tests/test_api_integration.py::test_health_returns_ok_when_dependencies_are_available \
  tests/test_api_integration.py::test_health_liveness_does_not_check_dependencies \
  tests/test_api_integration.py::test_health_check_never_runs_reaction_prediction \
  tests/test_api_integration.py::test_health_returns_503_when_database_is_unavailable

# Code quality / configuration checks
python -m compileall -q api agents Config database graph middleware schemas services tools utils scripts alembic
python -m pip check
python scripts/validate_env_docs.py
python -m pytest -q tests/test_ci_cd_config.py
```

The heavy Golden Dataset E2E suite (`tests/test_golden_pdf_e2e.py`) requires
the large fixture PDF and generated dataset assets under `tests/golden_dataset/`.
It is intentionally excluded from the required CI jobs and from the deploy test
command until those assets are committed and tracked as CI fixtures; run it
locally when the dataset is present.

The opt-in live ReactionT5v2 suite (`tests/live/`) is also excluded from the
deploy test command and from all PR validation job file lists. It runs only
when explicitly configured; see
[Opt-in live ReactionT5v2 integration tests](#opt-in-live-reactiont5v2-integration-tests).

The opt-in live ReactionT5v2 suite runs only when explicitly configured; see
[Opt-in live ReactionT5v2 integration tests](#opt-in-live-reactiont5v2-integration-tests):

```bash
REACTION_T5V2_LIVE_TEST=1 \
REACTION_T5V2_ENDPOINT=https://t5v2.example \
python -m pytest -q tests/live/test_reaction_t5v2_live.py
```

### Validate the Docker image locally

```bash
python scripts/validate_env_docs.py
docker build --pull -t chemstudio-backend:local .
docker run --rm --entrypoint python chemstudio-backend:local -m pip check
docker run --rm --entrypoint python chemstudio-backend:local \
  -c "import api.main, database.models; print('imports OK')"
docker run -d --name chemstudio-liveness-check \
  -e CHEMSTUDIO_HOST=0.0.0.0 \
  -e CLEANUP_WORKER_ENABLED=false \
  -e REQUIRE_LLM_API_KEYS=0 \
  -p 8000:8000 chemstudio-backend:local
curl --fail --silent http://127.0.0.1:8000/health/live
docker logs chemstudio-liveness-check
docker rm -f chemstudio-liveness-check
```

The image runs as the non-root `chemstudio` user, contains no `.env` files, and
installs only `requirements.txt` (no secrets are passed as build arguments). It
installs CPU-only PyTorch wheels before `requirements.txt` so Linux builds do
not pull unused multi-GB CUDA runtime libraries. Its `HEALTHCHECK` probes
`/health/live` (API-process liveness), which does not require the database or
ReactionT5v2. `/health` is the application/dependency readiness endpoint and
intentionally returns 503 in this dependency-free container smoke test because
PostgreSQL and the model endpoint are not configured there.

## Deployment workflow

`deploy.yml` runs on every successful push/merge to `main` and can be started
manually with **Actions → Deploy → Run workflow** (choose `staging` or
`production`).

### Authorization and gates

1. **Authorize Deployment** fails unless `github.ref` is
   `refs/heads/main`. Manual runs from a feature branch are rejected. The
   target environment must be `staging` or `production`; push-triggered runs
   always target `production`.
2. **Tests** runs the integration-capable test suite against ephemeral
   PostgreSQL/pgvector and Redis service containers using the isolated
   `chem_process_studio_test` database. It never reads production database
   secrets.
3. **Build and Push Image** validates required registry configuration, logs in
   with `REGISTRY_USERNAME` / `REGISTRY_PASSWORD`, and pushes exactly one
   immutable tag:
   `${REGISTRY_HOST}/${IMAGE_NAME}:${GITHUB_SHA}`.
4. **Deploy and Verify** runs in the selected GitHub Environment (with its
   protection rules/reviewers), validates the deployment webhook/health URLs,
   sends the deployment request, and runs post-deployment health checks.

GitHub Actions `needs` semantics enforce the gate order: **Build and Push
Image** runs only after the test job succeeds, and **Deploy and Verify** runs
only after authorization, tests, and image push all succeed. No
`continue-on-error` or unconditional `if` bypass is used for these jobs.

### GitHub Environments

Create two GitHub Environments, `staging` and `production`:

1. Add `REGISTRY_*`, `DEPLOY_WEBHOOK_*`, and optional diagnostics secrets/vars
   as environment-scoped configuration.
2. For `production`, add required reviewers and deployment branch protection
   (`main` only). Restrict manual approval to trusted operators.
3. For `staging`, use separate registry credentials or a separate image
   namespace if your registry supports it, and a separate
   `DEPLOY_HEALTH_URL`.

### Platform liveness and readiness probes

Configure the deployment platform for each environment with distinct probes:

- **Liveness probe:** `GET /health/live`. Expect HTTP 200 with
  `{"status": "ok", "api": "available"}`. This endpoint checks only that the
  API process is alive and never touches PostgreSQL or ReactionT5v2, so a
  dependency outage does not trigger unnecessary process restarts. The Docker
  image `HEALTHCHECK` uses this same path.
- **Readiness probe:** `GET /health`. Expect HTTP 200 with
  `status=ok`, `api=available`, `database=available`, and
  `model.configured=true`, `model.available=true`. It returns HTTP 503 while
  PostgreSQL or ReactionT5v2 is unavailable so the platform withholds traffic
  until the application and its dependencies are ready.
- **Do not swap them:** using `/health` for liveness would restart healthy
  processes during a database or model outage; using `/health/live` for
  readiness would route traffic before dependencies are available.
- `GET /health/db` and the other `GET /health/*` endpoints are supplemental
  diagnostics. They do not replace the `/health` readiness gate.

The deployment webhook payload carries these probe paths in its `health`
object so provider adapters can configure liveness/readiness consistently.
If an existing deployment platform cannot consume the webhook payload, follow
the deployment section below and configure the paths manually.

### Deployment webhook contract

The workflow posts JSON to `DEPLOY_WEBHOOK_URL` with
`Authorization: Bearer <DEPLOY_WEBHOOK_TOKEN>`:

```json
{
  "image": "registry.example.com/your-org/chemstudio-backend:<full-git-sha>",
  "commit": "<full-git-sha>",
  "environment": "staging",
  "health": {
    "liveness_path": "/health/live",
    "readiness_path": "/health"
  }
}
```

The deployment platform must respond with a 2xx status. It should pull the
immutable SHA-tagged image, update the target environment's runtime
environment variables/secrets (database URL, LLM keys, ReactionT5v2 endpoint,
CORS origins, etc.), configure the platform liveness probe to `/health/live`
and readiness probe to `/health`, and roll out the new container. If your
target does not support a webhook, replace only the "Trigger configured
deployment webhook" step with the provider's CLI/API while keeping the same
authorization, test, SHA-tagging, probe-path, and health-check gates.

## Post-deployment health checks

`scripts/post_deploy_healthcheck.py` performs the checks using only the Python
standard library. It probes liveness first, then readiness, then supplementary
database/pgvector details, then the prediction route:

| Check | Endpoint | Expected |
| --- | --- | --- |
| Liveness (API process) | `GET /health/live` | HTTP 200, `status=ok`, `api=available`; no dependency checks |
| Readiness (application + dependencies) | `GET /health` | HTTP 200, `status=ok`, `api=available`, `database=available`, `model.configured=true`, `model.available=true` |
| Database/pgvector details (supplementary) | `GET /health/db` | HTTP 200, `available=true` (includes pgvector/HNSW/table readiness) |
| Prediction endpoint availability | `GET /openapi.json` | HTTP 200 and `POST /predict` registered |

The workflow runs with bounded retries and exponential backoff:

- **Attempts:** 8
- **Initial delay:** 5 seconds
- **Backoff factor:** 2
- **Maximum delay:** 30 seconds
- **Per-request timeout:** 10 seconds

Delays are `5, 10, 20, 30, 30, 30, 30` seconds between failures, and no sleep
occurs after the final attempt or after success. All parameters are validated
(`attempts >= 1`, non-negative delays, `backoff_factor >= 1`).

Failures are classified in the report:

- `application` — API-process liveness `/health/live` failed or the API is
  unreachable, or readiness `/health` reports the API unavailable.
- `database` — readiness `/health` reports the database unavailable, or the
  supplementary `/health/db` details check fails.
- `reaction_t5v2` — readiness `/health` reports the ReactionT5v2 endpoint
  unconfigured or failing its health check (no reaction inference is run).
- `prediction_endpoint` — `POST /predict` is missing from the API surface.

The health-check step exits non-zero on failure, which fails the workflow
(no `continue-on-error` or `|| true` suppression). The workflow always uploads
an artifact named `deploy-health-<environment>-<sha>` containing
`deploy-health-report.json` (attempt history, delays, sanitized base URL and
classification). On failure it also captures `deploy-diagnostics.log` with
current `/health/live`, `/health/db`, `/health` responses and, when
`DEPLOY_DIAGNOSTICS_URL` is configured, platform diagnostics using
`DEPLOY_DIAGNOSTICS_TOKEN` if present. Base URL credentials/query strings are
stripped and secrets are never printed.

Run the same script locally against any environment:

```bash
python scripts/post_deploy_healthcheck.py \
  --base-url https://api.example.com \
  --attempts 8 --initial-delay 5 --max-delay 30 --backoff-factor 2 \
  --report deploy-health-report.json
echo $?  # non-zero if any check failed
```

## Failed deployment handling

1. Open the failed **Deploy** workflow run. The **Deploy and Verify** job is
   failed and does not report success.
2. Download the `deploy-health-<environment>-<sha>` artifact and inspect
   `deploy-health-report.json` for the failure category and attempt history.
   Check `deploy-diagnostics.log` for captured health snapshots and optional
   platform diagnostics. If `DEPLOY_DIAGNOSTICS_URL` is not configured, inspect
   the target platform's application logs.
3. Use the failure category:
   - `application`: container failed to start or is unreachable — check image
     pull, runtime env variables (`DATABASE_URL`, `CORS_ORIGINS`, secrets) and
     startup logs.
   - `database`: database unreachable, wrong credentials, missing pgvector
     extension/HNSW index/tables, or migration not applied. Verify the target
     database and run the release migration process.
   - `reaction_t5v2`: `REACTION_T5V2_ENDPOINT` missing/unreachable or the model
     service rejected `/health`. The API can start without it, but `/health`
     returns degraded/503.
   - `prediction_endpoint`: wrong deployed application version or broken API
     routing.
4. Fix the cause, push a fix to `main` (or re-run manually against `staging`
   after configuration changes), and observe a new successful run. The
   workflow does not auto-rollback or auto-retry deployment.

## Rollback

Every deploy pushes an immutable SHA-tagged image; no mutable `latest` tag is
used. Roll back by redeploying the last known-good image:

1. Identify the previous successful commit SHA from the Deploy workflow
   history or target platform release history.
2. In the target platform, redeploy
   `${REGISTRY_HOST}/${IMAGE_NAME}:<previous-good-sha>` to the environment
   (or use the platform's rollback-to-release feature). Keep the same runtime
   secrets/variables for that environment.
3. Run the health check against the rolled-back URL and confirm exit code 0:
   ```bash
   python scripts/post_deploy_healthcheck.py \
     --base-url "$DEPLOY_HEALTH_URL" \
     --attempts 8 --initial-delay 5 --max-delay 30
   ```
4. For application-only regressions, reverting the offending commit on `main`
   and letting Deploy build a new SHA-tagged image is also valid.
5. **Database changes:** the Alembic downgrade is intentionally irreversible
   (`0001_document_pgvector` raises on downgrade because dropping embeddings
   would destroy verified data). If a deployment included an incompatible
   schema change, restore the pre-deployment PostgreSQL backup first, then
   redeploy the previous application image. The legacy Chroma/BM25 rollback
   data path is retained for recovery/repair work; follow the database design
   and production-readiness reports for backup/restore procedures.
6. After rollback, confirm `/health`, `/health/db`, and `/health/live`, and
   monitor logs before closing the incident. Record the incident and the
   rollback image SHA.

## Security notes

- PR/Docker validation workflows never receive deployment secrets and use
  `pull_request` (never `pull_request_target`).
- Workflows run with least-privilege `contents: read`; the deploy build job
  receives only registry/destination environment secrets via `env` or action
  inputs, never interpolated into shell scripts or logs.
- Actions are pinned to reviewed versions; prefer commit-SHA pinning when
  updating actions. Review dependency/action updates before merging.
- Docker images contain no `.env` files, no API keys, no database URLs, and no
  model credentials. Docker validation scans the image environment/history and
  filesystem for secret material and fails on matches.
- CI integration tests use ephemeral service containers and require database
  names ending in `_test`; the deploy test job never references production
  database secrets.
- Keep `staging` and `production` GitHub Environments separate with their own
  credentials, health URLs, and protection rules. Never enable
  `ACTIONS_STEP_DEBUG` or print environment variables in deployment steps.
- No AWS integration currently exists. If AWS is added later, use GitHub OIDC
  federation with short-lived role credentials and never store long-lived
  AWS access keys in GitHub secrets.
