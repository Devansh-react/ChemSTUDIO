import os
from functools import lru_cache

from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    database_url: str = "postgresql+psycopg://chemstudio:chemstudio_dev@localhost:5432/chem_process_studio"

    environment: str = "development"
    embedding_model: str = "BAAI/bge-small-en-v1.5"
    # bge-small-en-v1.5 produces 384-dimensional vectors. The dimension is
    # validated against every generated vector before it is stored.
    embedding_dimension: int = 384
    embedding_model_revision: str = "bge-small-en-v1.5-v1"
    # "fastembed" is the production provider; "deterministic" is a stable
    # hashing provider used only by tests and offline CI.
    embedding_provider: str = "fastembed"
    model: str = "nvidia/nemotron-3-ultra-550b-a55b"
    # ReactionT5v2 prediction service. The endpoint is explicit; there is no
    # default or fallback to the legacy Modal endpoint (MODEL_ENDPOINT).
    reaction_t5v2_endpoint: str = ""
    reaction_t5v2_timeout: float = 60.0
    reaction_t5v2_num_beams: int = 5
    reaction_t5v2_num_return_sequences: int = 5
    mistral_api_key: str | None = None
    nemotron_api_key: str | None = None
    nemotron_model: str = "nvidia/nemotron-3-ultra-550b-a55b"
    nemotron_base_url: str = "https://openrouter.ai/api/v1"

    chroma_persist_directory: str = "database/chroma"
    chroma_collection_name: str = "chemistry_literature_bge_small"
    bm25_index_path: str = "database/bm25_index.json"

    cors_origins: str = (
        "http://localhost:8501,http://127.0.0.1:8501"
    )
    upload_directory: str = "database/uploads"
    max_pdf_upload_bytes: int = 20 * 1024 * 1024
    max_documents_per_user: int = 500
    max_user_storage_bytes: int = 2 * 1024 * 1024 * 1024
    pdf_context_allowed_roots: str = "."
    # Legacy server-path pdf_context is unsafe for multi-tenant deployments.
    # It must be explicitly enabled for local development only.
    allow_legacy_pdf_context: bool = False
    legacy_pdf_context_max_files: int = 10

    # Request protection. The in-process limits are intentionally modest; a
    # shared Redis-backed limiter should replace them in multi-worker prod.
    upload_rate_limit_per_minute: int = 20
    predict_rate_limit_per_minute: int = 60
    login_max_attempts: int = 5
    login_lockout_seconds: int = 300
    max_concurrent_predictions: int = 8
    request_timeout_seconds: float = 120.0

    # Background cleanup worker. The worker is safe to run in every API
    # process because jobs are claimed with row locks, but it can be disabled
    # when a dedicated worker process is used instead.
    cleanup_worker_enabled: bool = True
    cleanup_worker_poll_seconds: float = 5.0
    cleanup_worker_batch_size: int = 10
    cleanup_worker_lease_seconds: int = 300
    cleanup_worker_health_stale_seconds: int = 60
    cleanup_max_retries: int = 10
    cleanup_retry_delay_seconds: int = 60
    cleanup_retry_max_delay_seconds: int = 3600
    # Expired API idempotency rows are purged by the cleanup worker at most
    # once per interval. Set to 0 to disable periodic bulk purging.
    idempotency_purge_interval_seconds: int = 3600

    # Shared rate limiting. With no REDIS_URL the in-process store is used;
    # `auto` selects Redis as soon as a URL is configured. On Redis errors the
    # default `fallback` mode keeps enforcing limits locally, while `closed`
    # rejects protected requests until Redis is healthy.
    redis_url: str | None = None
    rate_limit_backend: str = "auto"
    rate_limit_redis_failure_mode: str = "fallback"
    rate_limit_redis_prefix: str = "chemstudio:ratelimit"

    # PostgreSQL connection pool.
    db_pool_size: int = 10
    db_max_overflow: int = 20
    db_pool_timeout_seconds: float = 30.0
    db_pool_recycle_seconds: int = 1800

    # Index-version retention. Active versions are never eligible.
    index_retention_min_age_days: int = 7
    index_retention_keep_versions: int = 0
    index_retention_batch_size: int = 100

    # Observability.
    log_level: str = "INFO"
    log_format: str = "json"
    health_storage_cache_seconds: int = 60

    max_predictor_retries: int = 3
    max_retriever_retries: int = 2
    max_verifier_retries: int = 2
    max_workflow_retries: int = 5

    llm_timeout_seconds: float = 20.0
    llm_max_retries: int = 1
    require_llm_api_keys: bool = False

    min_confidence: float = 0.60
    top_k: int = 5
    mmr_k: int = 10

    class Config:
        env_file = ".env"
        env_file_encoding = "utf-8"
        case_sensitive = False
        extra = "ignore"

    @property
    def model_endpoint(self) -> str:
        """Deprecated compatibility attribute; legacy endpoint is unused."""
        return ""


@lru_cache
def get_settings() -> Settings:
    return Settings()