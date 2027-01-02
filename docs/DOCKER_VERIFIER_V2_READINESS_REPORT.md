# ChemSTUDIO Docker Verifier v2 Readiness Report

## Build

- Dockerfile: `Dockerfile`
- Compose file: root `docker-compose.yml`
- Image: `chemstudio:verifier-v2`
- Image ID: `sha256:30bcd49b9438fb22fa7b06734cfd689a0a13274848931335d5c3ef670af2cb07`
- Image size: `3.7GB`
- Build result: successful
- Dependency result: `pip check` reported no broken requirements
- Runtime user: non-root `chemstudio`

The image copies the application packages, including:

- `tools/verification/product_correctness.py`
- `tools/verification/reference_extraction.py`
- `tools/verification/evidence_judge.py`
- `tools/verification/reference_pipeline.py`

The Docker entrypoint runs the existing async database initialization/migration
path before starting `python -m api`.

## Configuration

Modified or added:

- `Dockerfile`: database-initializing entrypoint and existing liveness check.
- `docker-compose.yml`: backend, PostgreSQL/pgvector, Redis, health checks,
  service dependencies, persistent volumes, and internal service URLs.
- `.env.example`: database, Redis, LLM, embedding, and Docker model endpoint
  placeholders.
- `scripts/docker_entrypoint.py`: initializes the schema and starts the API.

The ReactionT5v2 service remains an external dependency, as in the existing
architecture. Compose defaults to `host.docker.internal:8000` through
`DOCKER_REACTION_T5V2_ENDPOINT`; it does not create or assume a model image.
LLM keys are read from the local environment and are not copied into the image
or committed configuration.

## Runtime validation

Compose services after startup:

- backend: healthy, `0.0.0.0:8000`
- PostgreSQL/pgvector: healthy, PostgreSQL 15.20, pgvector 1.0.0
- Redis: healthy, Redis 7.x

Health checks:

- `/health/live`: HTTP 200
- `/health`: HTTP 200; API, database, and model available
- `/health/db`: HTTP 200; vector(384), valid HNSW index, no missing tables
- `/health/worker`: HTTP 200; cleanup worker running

One authenticated live `/predict` request through the container returned HTTP
200 with a prediction and `correctness_label=UNCERTAIN` because no trusted
reference was supplied. PostgreSQL was then queried directly and confirmed the
latest prediction row persisted `correctness_label=UNCERTAIN` and
`structural_validation_status=PASS`.

## Containerized verifier tests

Executed inside the backend container:

- trusted matching reference → `CORRECT`
- trusted mismatch → `INCORRECT`
- invalid predicted SMILES → `INCORRECT`
- missing trusted reference → `UNCERTAIN`
- conflicting references → `UNCERTAIN`
- RAG extraction and provenance validation → passed
- LLM evidence-judge JSON validation → passed using a deterministic smoke
  response; no paid provider call was required for this check
- API OpenAPI schema exposes `correctness_label` → passed

Host-side focused regression coverage:

- verifier/RAG/ranker suite: **57 passed**
- compilation and import checks: **passed**
- existing dependency warnings: Pydantic Config deprecation and
  `langchain-community` deprecation

## Remaining issues

1. The full repository suite was attempted but the existing API test batch
   did not reach a result summary within the bounded run. Collection enters
   `api.routes` and imports `agents.retriever` → `tools.retrieval.RAG_tool` →
   `tools.retrieval.pdf_loader` → `sentence_transformers`/PyTorch DLL loading
   on Windows. It is not reported as passed; no test failure was observed.
2. The model service is external to this image; its availability must be
   supplied through `DOCKER_REACTION_T5V2_ENDPOINT` in another environment.
3. Generic literature prose is not promoted to a trusted reference unless an
   explicit product extraction and evidence-judge assessment succeed.
4. Compose intentionally preserves the existing database/Redis volumes. A
   warning may appear because those volumes were originally created by the
   DB-only Compose project; no volume data was deleted.

## Conclusion

The development/staging image builds and runs the latest correctness verifier,
RAG reference extraction, and LLM evidence judge. Container health,
dependencies, API response exposure, persistence, and all three correctness
outcomes have been verified. This is Docker readiness evidence, not a claim of
production readiness or of a complete unblocked repository-wide test suite.
