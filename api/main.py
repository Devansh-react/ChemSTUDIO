import asyncio
import logging
import sys
from contextlib import asynccontextmanager

# psycopg's async driver is incompatible with Windows' default Proactor loop.
# Set this before importing any route or database modules.
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from fastapi import Depends, FastAPI, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text

from Config.provider_keys import ensure_provider_keys
from Config.settings import get_settings
from api.auth import get_db_service
from api.document_routes import router as document_router
from api.errors import configure_openapi_error_responses, register_exception_handlers
from api.routes import router
from api.auth_routes import router as auth_router
from database.database import check_database_health
from database.service import DatabaseService
from middleware.logging import RequestContextMiddleware, configure_logging
from middleware.rate_limit import close_rate_limit_store, get_rate_limit_health
from middleware.timeout import RequestTimeoutMiddleware
from services.cleanup_worker import (
    get_worker_health,
    start_cleanup_worker,
    stop_cleanup_worker,
)
from services.monitoring_service import (
    check_storage_health,
    embedding_health,
    metrics_snapshot,
)
from tools.prediction.Rxn_predict_tool import (
    ReactionPredictor,
    resolve_legacy_model_endpoint,
)
from tools.prediction.reaction_t5v2_adapter import (
    resolve_reaction_t5v2_endpoint,
)


logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_: FastAPI):
    """Validate configuration, start background work, and close cleanly."""
    configure_logging()
    ensure_provider_keys()
    settings = get_settings()
    if settings.cleanup_worker_enabled:
        await start_cleanup_worker()
    try:
        yield
    finally:
        await stop_cleanup_worker()
        await close_rate_limit_store()


app = FastAPI(

    title="Chem Process Studio",

    lifespan=lifespan,

    version="1.0.0",

    description="""
Multi-Agent Chemical Reaction Prediction Platform
"""
)

_cors_origins = [
    origin.strip()
    for origin in get_settings().cors_origins.split(",")
    if origin.strip() and origin.strip() != "*"
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=False,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=[
        "X-API-Key",
        "Content-Type",
        "Accept",
        "Origin",
        "X-Request-ID",
        "Idempotency-Key",
    ],
    expose_headers=["X-Request-ID", "Idempotency-Replayed"],
    max_age=600,
)

app.add_middleware(
    RequestTimeoutMiddleware,
    timeout_seconds=get_settings().request_timeout_seconds,
)

# The request-context middleware is added last so it wraps the timeout and CORS
# layers and every response, including errors, carries X-Request-ID.
app.add_middleware(RequestContextMiddleware)

register_exception_handlers(app)
configure_openapi_error_responses(app)

app.include_router(router)
app.include_router(auth_router)
app.include_router(document_router)


def _model_health() -> dict:
    """Return sanitized prediction-model availability information.

    The ReactionT5v2 endpoint (``REACTION_T5V2_ENDPOINT``) is preferred. An
    explicitly configured legacy ``MODEL_ENDPOINT`` (never the retired Modal
    deployment) is still checked for backward compatibility. This probe uses
    only ``GET /health`` and never runs reaction inference.
    """
    t5v2_configured = bool(resolve_reaction_t5v2_endpoint())
    legacy_configured = bool(resolve_legacy_model_endpoint())
    configured = t5v2_configured or legacy_configured

    if not configured:
        return {
            "configured": False,
            "available": False,
            "detail": "Prediction model endpoint is not configured.",
        }

    try:
        predictor = ReactionPredictor(
            {"canonical_smiles": "", "mechanism": ""}
        )
        try:
            available = predictor.check_health(timeout=2)
        finally:
            predictor.close()
        return {
            "configured": True,
            "available": available,
            "detail": (
                None
                if available
                else "Prediction model health check failed."
            ),
        }
    except Exception:
        return {
            "configured": True,
            "available": False,
            "detail": "Prediction model health check failed.",
        }


@app.get("/")
async def home():

    return {
        "message": "Chem Process Studio API Running"
    }


@app.get("/health/live")
async def liveness():
    """API-process liveness probe; never touches database or model deps."""
    return {
        "status": "ok",
        "api": "available",
    }


@app.get("/health")
async def health(
    db_service: DatabaseService = Depends(get_db_service),
):
    """Application/dependency readiness: API, database, and model availability.

    Returns HTTP 200 only when the API, PostgreSQL, and ReactionT5v2 are all
    ready; otherwise returns HTTP 503 so deployment platforms withhold traffic.
    """
    database_status = "available"
    try:
        async with db_service.db.session() as session:
            await session.execute(text("SELECT 1"))
    except Exception:
        database_status = "unavailable"

    # Uses the model service's lightweight /health route when available. It
    # never submits a reaction for inference.
    model_status = _model_health()
    healthy = (
        database_status == "available"
        and model_status.get("available") is True
    )

    return JSONResponse(
        status_code=(
            status.HTTP_200_OK
            if healthy
            else status.HTTP_503_SERVICE_UNAVAILABLE
        ),
        content={
            "status": "ok" if healthy else "degraded",
            "api": "available",
            "database": database_status,
            "model": model_status,
        },
    )


@app.get("/health/db")
async def database_health(
    db_service: DatabaseService = Depends(get_db_service),
):
    """Readiness details for PostgreSQL, pgvector, HNSW, and required tables."""
    result = await check_database_health(db_service.db)
    return JSONResponse(
        status_code=(
            status.HTTP_200_OK
            if result.get("available")
            else status.HTTP_503_SERVICE_UNAVAILABLE
        ),
        content=result,
    )


@app.get("/health/worker")
async def worker_health():
    """Health and progress of the background cleanup worker."""
    result = get_worker_health()
    healthy = bool(result.get("healthy"))
    return JSONResponse(
        status_code=(
            status.HTTP_200_OK
            if healthy
            else status.HTTP_503_SERVICE_UNAVAILABLE
        ),
        content=result,
    )


@app.get("/health/embedding")
async def embedding_health_endpoint():
    result = embedding_health()
    return JSONResponse(
        status_code=(
            status.HTTP_200_OK
            if result.get("available")
            else status.HTTP_503_SERVICE_UNAVAILABLE
        ),
        content=result,
    )


@app.get("/health/storage")
async def storage_health_endpoint():
    result = await check_storage_health()
    return JSONResponse(
        status_code=(
            status.HTTP_200_OK
            if result.get("available")
            else status.HTTP_503_SERVICE_UNAVAILABLE
        ),
        content=result,
    )


@app.get("/health/rate-limit")
async def rate_limit_health():
    result = await get_rate_limit_health()
    return JSONResponse(
        status_code=(
            status.HTTP_200_OK
            if result.get("healthy")
            else status.HTTP_503_SERVICE_UNAVAILABLE
        ),
        content=result,
    )


@app.get("/health/metrics")
async def metrics_health():
    """Process-local counters and latency summaries for operational probes."""
    return metrics_snapshot()
