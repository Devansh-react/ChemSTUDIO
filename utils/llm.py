import logging
import os

from dotenv import load_dotenv
from langchain_openai import ChatOpenAI
from openai import APIConnectionError, APIStatusError, APITimeoutError

load_dotenv()

logger = logging.getLogger(__name__)

# Statuses that should be handled by trying the other provider instead of
# failing the request. 4xx request-shape errors are intentionally excluded.
_FALLBACK_STATUS_CODES = {401, 402, 403, 408, 409, 429}
_FALLBACK_MARKERS = (
    "credit",
    "insufficient",
    "quota",
    "rate limit",
    "timeout",
    "timed out",
    "connection",
    "unreachable",
)


class LLMUnavailableError(RuntimeError):
    """All configured LLM providers failed.

    ``failures`` contains sanitized diagnostics (provider name, exception
    type, HTTP status) for internal logs. The exception message is safe to
    expose to callers because it never includes provider response bodies or
    credentials.
    """

    def __init__(self, failures: list[dict]):
        self.failures = failures
        super().__init__("LLM providers are unavailable.")


def _is_credit_error(error: Exception) -> bool:
    """Check if error is due to credit exhaustion (402)."""
    if isinstance(error, APIStatusError):
        return error.status_code == 402
    if hasattr(error, "status_code"):
        return error.status_code == 402
    error_str = str(error).lower()
    return (
        "402" in error_str
        or "credit" in error_str
        or "insufficient" in error_str
    )


def _status_code(error: Exception) -> int | None:
    status_code = getattr(error, "status_code", None)
    try:
        return int(status_code) if status_code is not None else None
    except (TypeError, ValueError):
        return None


def _is_fallback_error(error: Exception) -> bool:
    """Return whether another provider may succeed after this error."""
    status_code = _status_code(error)
    if status_code is not None:
        return status_code in _FALLBACK_STATUS_CODES or status_code >= 500

    if isinstance(
        error, (APIConnectionError, APITimeoutError, TimeoutError, ConnectionError)
    ):
        return True

    if isinstance(error, ValueError):
        # Missing or blank provider credentials.
        return True

    error_text = str(error).lower()
    return any(marker in error_text for marker in _FALLBACK_MARKERS)


def _describe_failure(provider: str, error: Exception) -> dict:
    """Build a sanitized internal failure record (never includes secrets)."""
    return {
        "provider": provider,
        "error_type": type(error).__name__,
        "status_code": _status_code(error),
    }


def _env_number(name: str, default: float, cast=float, minimum: float = 1):
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = cast(raw)
    except (TypeError, ValueError):
        return default
    return value if value >= minimum else default


def _read_api_key(variable: str) -> str:
    """Read a provider key, strip surrounding whitespace, and fail safely."""
    raw = os.getenv(variable)
    api_key = (raw or "").strip()
    if not api_key:
        raise ValueError(f"{variable} not found in environment.")
    if raw != api_key:
        os.environ[variable] = api_key
    return api_key


def _model_kwargs() -> dict:
    return {
        "temperature": 0.7,
        # The OpenAI client retries transient failures once, then call_llm
        # switches providers. This bounds total latency without hiding errors.
        "max_retries": int(
            _env_number("LLM_MAX_RETRIES", 1, int, minimum=0)
        ),
        "timeout": _env_number("LLM_TIMEOUT_SECONDS", 20.0, float),
        "max_tokens": 2048,
    }


def get_mistral_model() -> ChatOpenAI:
    """
    Returns the configured Mistral model (fallback provider).
    Default: direct Mistral API - free tier model.
    """
    api_key = _read_api_key("MISTRAL_API_KEY")
    model_name = os.getenv("MISTRAL_MODEL", "open-mistral-7b")
    base_url = os.getenv("MISTRAL_BASE_URL", "https://api.mistral.ai/v1")

    return ChatOpenAI(
        model=model_name,
        api_key=lambda: api_key,
        base_url=base_url,
        **_model_kwargs(),
    )


def get_nemotron_model() -> ChatOpenAI:
    """
    Returns the configured Nemotron 3 Ultra model (primary provider).
    Default: direct NVIDIA API (separate credits from OpenRouter).
    """
    api_key = _read_api_key("NEMOTRON_API_KEY")
    model_name = os.getenv("NEMOTRON_MODEL", "nvidia/nemotron-3-ultra")
    base_url = os.getenv(
        "NEMOTRON_BASE_URL", "https://integrate.api.nvidia.com/v1"
    )

    return ChatOpenAI(
        model=model_name,
        api_key=lambda: api_key,
        base_url=base_url,
        **_model_kwargs(),
    )


def get_llm_model() -> ChatOpenAI:
    """
    Returns the primary model (NVIDIA Nemotron) with Mistral as fallback.
    """
    try:
        return get_nemotron_model()
    except ValueError:
        return get_mistral_model()


def call_llm(prompt: str):
    """
    Invoke the primary provider, then the fallback provider on transient,
    credit, authentication, or configuration errors.

    Raises ``LLMUnavailableError`` with sanitized structured diagnostics when
    every provider fails.
    """
    failures: list[dict] = []

    for provider, factory in (
        ("nemotron", get_nemotron_model),
        ("mistral", get_mistral_model),
    ):
        try:
            llm = factory()
            return llm.invoke(prompt)
        except Exception as error:
            if not _is_fallback_error(error):
                raise

            failures.append(_describe_failure(provider, error))
            logger.warning(
                "LLM provider failed; trying fallback if available: %s",
                failures[-1],
            )

    raise LLMUnavailableError(failures)
