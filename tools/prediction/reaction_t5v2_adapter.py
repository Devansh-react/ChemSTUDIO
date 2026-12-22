"""HTTP adapter for the ReactionT5v2 prediction service.

The adapter is deliberately limited to transport, request-shape construction,
response validation, and normalization. It does not validate chemistry, rank
candidates, or interpret model scores as probabilities.

Confirmed service contract used here::

    GET  /health
    POST /predict/forward
         {"reactant": "...", "reagent": "",
          "num_beams": 5, "num_return_sequences": 5}
      -> {"task": "...", "input": "...", "model": "...",
          "predictions": [
              {"rank": 1, "smiles": "...", "score": -0.12}
          ]}

Normalized success shape::

    {"success": True,
     "model": "...", "task": "...",
     "candidates": [
         {"model_rank": 1, "smiles": "...", "model_score": -0.12}
     ],
     "metadata": {"candidate_count": 1}}

Failures are returned as a structured dictionary with ``success: False`` and
an ``error`` object by :meth:`ReactionT5v2Adapter.predict_forward`; callers
that prefer exceptions can use :meth:`ReactionT5v2Adapter.predict_or_raise`.
"""

from __future__ import annotations

import json
import logging
import math
import os
import time
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

import requests
from requests import HTTPError as RequestsHTTPError

from Config.settings import Settings
from Config.settings import get_settings as _settings_getter

# Keep a module attribute so tests can monkeypatch ``get_settings``.
get_settings = _settings_getter

logger = logging.getLogger(__name__)


def _safe_endpoint_identifier(url: str) -> str:
    """Return an origin-only endpoint identifier that is safe to log.

    Userinfo, path, query string, and fragment are intentionally excluded so
    credentials, API keys, or opaque path tokens cannot leak into logs.
    """
    try:
        parts = urlsplit(str(url or "").strip())
        hostname = parts.hostname
        if parts.scheme not in {"http", "https"} or not hostname:
            return "<invalid-endpoint>"
        if ":" in hostname and not hostname.startswith("["):
            hostname = f"[{hostname}]"
        try:
            port = parts.port
        except ValueError:
            port = None
        origin = f"{parts.scheme}://{hostname}"
        return f"{origin}:{port}" if port is not None else origin
    except Exception:
        return "<invalid-endpoint>"


class PredictionAPIError(Exception):
    """Base Prediction API exception with structured error metadata."""

    error_type = "api_error"

    def __init__(
        self,
        message: str,
        *,
        error_type: str | None = None,
        status_code: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = str(message)
        if error_type is not None:
            self.error_type = error_type
        self.status_code = status_code
        self.details = details or {}

    def to_error(self) -> dict[str, Any]:
        """Return the serializable structured error object."""
        return {
            "type": self.error_type,
            "message": self.message,
            "status_code": self.status_code,
        }

    def to_result(
        self,
        *,
        model: str | None = None,
        task: str | None = None,
    ) -> dict[str, Any]:
        """Return a normalized failure envelope."""
        return {
            "success": False,
            "model": model,
            "task": task,
            "candidates": [],
            "metadata": {"candidate_count": 0},
            "error": self.to_error(),
        }


class PredictionTimeoutError(PredictionAPIError):
    """Prediction API timeout."""

    error_type = "timeout"


class PredictionConnectionError(PredictionAPIError):
    """Prediction API connection error."""

    error_type = "connection_error"


class ReactionT5v2HTTPError(PredictionAPIError):
    """Prediction API returned a non-success HTTP status."""

    error_type = "http_error"


class ReactionT5v2ResponseError(PredictionAPIError):
    """Prediction API returned malformed JSON or a malformed response body."""

    error_type = "invalid_response"


class ReactionT5v2ConfigurationError(ValueError):
    """ReactionT5v2 configuration is missing or invalid."""


# Stable aliases for callers that prefer adapter-specific exception names.
ReactionT5v2Error = PredictionAPIError
ReactionT5v2AdapterError = PredictionAPIError

_REAGENT_FIELD_ORDER = (
    "reagent",
    "reagents",
    "oxidant",
    "reducing_agent",
    "catalyst",
    "solvent",
    "temperature",
    "pressure",
    "time",
)


def _current_settings() -> Any:
    """Return current settings without leaking a stale cached test override.

    Callers may monkeypatch ``reaction_t5v2_adapter.get_settings``; if they
    do, honor the patched callable. Otherwise instantiate ``Settings()`` so
    environment changes between tests are observed immediately.
    """
    getter = globals().get("get_settings")
    if getter is not None and getter is not _settings_getter:
        try:
            return getter()
        except Exception:
            return None
    try:
        return Settings()
    except Exception:
        return None


def _read_setting(env_name: str, setting_name: str, default: Any = None) -> Any:
    """Read an explicit environment override before Settings (test friendly)."""
    env_value = os.getenv(env_name)
    if env_value is not None and str(env_value).strip() != "":
        return env_value
    settings = _current_settings()
    if settings is not None:
        value = getattr(settings, setting_name, None)
        if value is not None:
            return value
    return default


def resolve_reaction_t5v2_endpoint() -> str:
    """Return the configured ReactionT5v2 base URL, or an empty string.

    Legacy ``MODEL_ENDPOINT`` / ``Settings.model_endpoint`` values are
    intentionally never consulted here. This prevents an unconfigured
    deployment from silently falling back to the old Modal URL.
    """
    env_value = os.getenv("REACTION_T5V2_ENDPOINT")
    if env_value is not None:
        return str(env_value).strip().rstrip("/")
    raw = _read_setting(
        "REACTION_T5V2_ENDPOINT", "reaction_t5v2_endpoint", ""
    )
    return str(raw or "").strip().rstrip("/")


def _positive_float(value: Any, name: str) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError) as error:
        raise ReactionT5v2ConfigurationError(
            f"{name} must be a positive number."
        ) from error
    if not math.isfinite(parsed) or parsed <= 0:
        raise ReactionT5v2ConfigurationError(
            f"{name} must be a positive number."
        )
    return parsed


def _positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise ReactionT5v2ConfigurationError(
            f"{name} must be a positive integer."
        )
    try:
        if isinstance(value, float) and not value.is_integer():
            raise ValueError
        parsed = int(value)
    except (TypeError, ValueError) as error:
        raise ReactionT5v2ConfigurationError(
            f"{name} must be a positive integer."
        ) from error
    if parsed <= 0:
        raise ReactionT5v2ConfigurationError(
            f"{name} must be a positive integer."
        )
    return parsed


def _format_condition_value(value: Any) -> str:
    if isinstance(value, (list, tuple)):
        return ", ".join(_format_condition_value(item) for item in value)
    if isinstance(value, dict):
        return json.dumps(value, sort_keys=True, default=str)
    return str(value)


def format_conditions_as_reagent(conditions: Any) -> str:
    """Flatten all condition fields into the T5v2 ``reagent`` string.

    The ReactionT5v2 request only exposes ``reactant`` and ``reagent``. To
    avoid silently discarding condition fields (including unknown keys), all
    non-empty fields are serialized deterministically into ``reagent``. For a
    single ``{"reagent": "PCC"}`` condition the result is simply ``"PCC"``;
    additional fields are appended as ``key: value`` pairs.
    """
    if conditions is None:
        return ""
    if not isinstance(conditions, Mapping):
        raise ValueError("Reaction conditions must be a mapping.")

    ordered_keys = [key for key in _REAGENT_FIELD_ORDER if key in conditions]
    ordered_keys.extend(
        key for key in conditions if key not in _REAGENT_FIELD_ORDER
    )

    parts: list[str] = []
    for key in ordered_keys:
        value = conditions.get(key)
        if value is None or value == "" or value == [] or value == {}:
            continue
        formatted = _format_condition_value(value)
        if not formatted.strip():
            continue
        if key in ("reagent", "reagents"):
            parts.append(formatted)
        else:
            parts.append(f"{key}: {formatted}")
    return "; ".join(parts)


class ReactionT5v2Adapter:
    """Thin, validated HTTP client for the ReactionT5v2 model service."""

    def __init__(
        self,
        endpoint: str | None = None,
        timeout: float | None = None,
        num_beams: int | None = None,
        num_return_sequences: int | None = None,
        *,
        session: requests.Session | None = None,
        health_session: requests.Session | None = None,
        base_url: str | None = None,
    ) -> None:
        resolved_endpoint = endpoint if endpoint is not None else base_url
        if resolved_endpoint is None:
            resolved_endpoint = resolve_reaction_t5v2_endpoint()
        self.endpoint = str(resolved_endpoint or "").strip().rstrip("/")
        if not self.endpoint:
            raise ReactionT5v2ConfigurationError(
                "REACTION_T5V2_ENDPOINT not found."
            )
        self.base_url = self.endpoint

        raw_timeout = (
            timeout
            if timeout is not None
            else _read_setting(
                "REACTION_T5V2_TIMEOUT", "reaction_t5v2_timeout", 60.0
            )
        )
        self.timeout = _positive_float(raw_timeout, "REACTION_T5V2_TIMEOUT")

        raw_num_beams = (
            num_beams
            if num_beams is not None
            else _read_setting(
                "REACTION_T5V2_NUM_BEAMS", "reaction_t5v2_num_beams", 5
            )
        )
        self.num_beams = _positive_int(
            raw_num_beams, "REACTION_T5V2_NUM_BEAMS"
        )

        raw_num_return_sequences = (
            num_return_sequences
            if num_return_sequences is not None
            else _read_setting(
                "REACTION_T5V2_NUM_RETURN_SEQUENCES",
                "reaction_t5v2_num_return_sequences",
                5,
            )
        )
        self.num_return_sequences = _positive_int(
            raw_num_return_sequences,
            "REACTION_T5V2_NUM_RETURN_SEQUENCES",
        )

        self.session = session or requests.Session()
        self.health_session = health_session or requests.Session()
        self.base_url = self.endpoint
        self.root_url = f"{self.endpoint}/"
        self.models_url = f"{self.endpoint}/models"
        self.v1_models_url = f"{self.endpoint}/v1/models"
        self.predict_endpoint = f"{self.endpoint}/predict/forward"
        self.health_url = f"{self.endpoint}/health"

    # ------------------------------------------------------------------
    # Health / lifecycle
    # ------------------------------------------------------------------

    def check_health(self, timeout: float | None = None) -> bool:
        """Return whether the ReactionT5v2 ``GET /health`` endpoint is up."""
        effective_timeout = self.timeout if timeout is None else timeout
        started = time.perf_counter()
        try:
            response = self.health_session.get(
                self.health_url,
                timeout=effective_timeout,
            )
        except requests.Timeout:
            self._log_health_check(
                outcome="timeout",
                started=started,
                status_code=None,
                detail="Health check timed out.",
            )
            return False
        except requests.RequestException:
            self._log_health_check(
                outcome="connection_error",
                started=started,
                status_code=None,
                detail="Health check request failed.",
            )
            return False
        except Exception:
            self._log_health_check(
                outcome="connection_error",
                started=started,
                status_code=None,
                detail="Health check request failed.",
            )
            return False

        status_code = getattr(response, "status_code", None)
        status_code = status_code if isinstance(status_code, int) else None
        healthy: bool | None = None
        ok = getattr(response, "ok", None)
        if ok is not None:
            try:
                healthy = bool(ok)
            except Exception:
                healthy = None
        if healthy is None:
            healthy = isinstance(status_code, int) and 200 <= status_code < 400
        self._log_health_check(
            outcome="success" if healthy else "unhealthy",
            started=started,
            status_code=status_code,
            detail=(
                None
                if healthy
                else "Health endpoint returned an unhealthy response."
            ),
        )
        return healthy

    def _log_health_check(
        self,
        *,
        outcome: str,
        started: float,
        status_code: int | None,
        detail: str | None,
    ) -> None:
        extra: dict[str, Any] = {
            "endpoint": _safe_endpoint_identifier(self.health_url),
            "route": "/health",
            "method": "GET",
            "outcome": outcome,
            "duration_ms": round(
                (time.perf_counter() - started) * 1000, 2
            ),
        }
        if status_code is not None:
            extra["status_code"] = status_code
        if detail:
            extra["detail"] = detail
        if outcome == "success":
            logger.debug("reaction_t5v2_health_checked", extra=extra)
        else:
            logger.warning("reaction_t5v2_health_failed", extra=extra)

    # Alias for callers that use the noun form.
    health = check_health

    def probe_service_endpoints(
        self, timeout: float | None = None
    ) -> dict[str, bool]:
        """Probe the confirmed read-only GET routes without running inference.

        ``/health`` is the authoritative health check. ``/``, ``/models`` and
        ``/v1/models`` are exposed by the service for discovery/diagnostics;
        they are never used for inference and failures do not raise here.
        """
        effective_timeout = self.timeout if timeout is None else timeout
        endpoints = (
            ("health", self.health_url),
            ("root", self.root_url),
            ("models", self.models_url),
            ("v1_models", self.v1_models_url),
        )
        results: dict[str, bool] = {}
        for name, url in endpoints:
            try:
                response = self.health_session.get(
                    url, timeout=effective_timeout
                )
            except Exception:
                results[name] = False
                continue
            ok = getattr(response, "ok", None)
            if ok is not None:
                try:
                    results[name] = bool(ok)
                    continue
                except Exception:
                    pass
            status_code = getattr(response, "status_code", None)
            results[name] = (
                isinstance(status_code, int) and 200 <= status_code < 400
            )
        return results

    def close(self) -> None:
        for session in (self.session, self.health_session):
            close = getattr(session, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass

    # ------------------------------------------------------------------
    # Request construction
    # ------------------------------------------------------------------

    def build_payload(
        self,
        reactant: Any,
        reagent: Any = "",
        *,
        num_beams: int | None = None,
        num_return_sequences: int | None = None,
        conditions: Any = None,
    ) -> dict[str, Any]:
        """Build the exact confirmed ReactionT5v2 forward request payload.

        Only the four confirmed keys are sent. RAG context, PDF paths,
        metadata, mechanism hints, and any extra request fields are never
        transmitted to the model service.
        """
        explicit_reagent = None
        if isinstance(conditions, Mapping):
            explicit_reagent = format_conditions_as_reagent(conditions)
        elif conditions is not None:
            raise ValueError("Reaction conditions must be a mapping.")
        elif isinstance(reagent, Mapping):
            explicit_reagent = format_conditions_as_reagent(reagent)
        if explicit_reagent is not None:
            reagent = explicit_reagent

        if isinstance(reactant, Mapping):
            resolved_reactant, resolved_reagent = self._extract_request_fields(
                reactant, reagent
            )
            if explicit_reagent is not None:
                resolved_reagent = explicit_reagent
        else:
            resolved_reactant, resolved_reagent = reactant, reagent

        if not isinstance(resolved_reactant, str) or not resolved_reactant.strip():
            raise ValueError(
                "ReactionT5v2 request requires a non-empty reactant SMILES "
                "string."
            )
        if isinstance(resolved_reagent, Mapping):
            resolved_reagent = format_conditions_as_reagent(resolved_reagent)
        if resolved_reagent is None:
            resolved_reagent = ""
        if not isinstance(resolved_reagent, str):
            raise ValueError("ReactionT5v2 reagent must be a string.")

        beams = (
            self.num_beams
            if num_beams is None
            else _positive_int(num_beams, "num_beams")
        )
        sequences = (
            self.num_return_sequences
            if num_return_sequences is None
            else _positive_int(
                num_return_sequences, "num_return_sequences"
            )
        )
        return {
            "reactant": resolved_reactant.strip(),
            "reagent": resolved_reagent,
            "num_beams": beams,
            "num_return_sequences": sequences,
        }

    @staticmethod
    def _extract_request_fields(
        reactant: Any,
        reagent: Any,
    ) -> tuple[Any, Any]:
        if isinstance(reactant, Mapping):
            request = reactant
            if "reactant" in request:
                resolved_reactant = request.get("reactant")
            elif "reactants" in request:
                resolved_reactant = request.get("reactants")
            else:
                resolved_reactant = None

            if "reagent" in request:
                raw_reagent = request.get("reagent", "")
                if isinstance(raw_reagent, Mapping):
                    resolved_reagent = format_conditions_as_reagent(raw_reagent)
                else:
                    resolved_reagent = raw_reagent
            elif "conditions" in request:
                resolved_reagent = format_conditions_as_reagent(
                    request.get("conditions")
                )
            else:
                resolved_reagent = reagent if reagent is not None else ""
            return resolved_reactant, resolved_reagent
        return reactant, reagent

    # ------------------------------------------------------------------
    # Response parsing / normalization
    # ------------------------------------------------------------------

    @staticmethod
    def _failure_result(
        error: PredictionAPIError,
        data: Any = None,
    ) -> dict[str, Any]:
        model = (
            data.get("model")
            if isinstance(data, dict) and isinstance(data.get("model"), str)
            else None
        )
        task = (
            data.get("task")
            if isinstance(data, dict) and isinstance(data.get("task"), str)
            else None
        )
        return error.to_result(model=model, task=task)

    @staticmethod
    def _response_error(message: str, *, error_type: str | None = None) -> ReactionT5v2ResponseError:
        return ReactionT5v2ResponseError(message, error_type=error_type)

    def parse_response(self, data: Any) -> dict[str, Any]:
        """Validate and normalize a ReactionT5v2 response body.

        Candidate scores are preserved as raw ``model_score`` values. They are
        never converted to probabilities, clamped, or used as ``confidence``.
        """
        if not isinstance(data, dict):
            raise self._response_error(
                "Prediction API returned an invalid response format."
            )

        if data.get("success") is False:
            raise self._response_error(
                "Prediction API returned an error response."
            )

        predictions = data.get("predictions")
        if not isinstance(predictions, list):
            raise self._response_error(
                "Prediction API returned a malformed response: "
                "predictions must be a list."
            )
        if not predictions:
            raise self._response_error(
                "Prediction API returned no predictions."
            )

        candidates: list[dict[str, Any]] = []
        seen_ranks: set[int] = set()
        for index, prediction in enumerate(predictions):
            if not isinstance(prediction, dict):
                raise self._response_error(
                    "Prediction API returned a malformed response: "
                    f"predictions[{index}] must be an object."
                )

            rank = prediction.get("rank")
            if isinstance(rank, bool) or not isinstance(rank, int) or rank < 1:
                raise self._response_error(
                    "Prediction API returned a malformed response: "
                    f"predictions[{index}].rank must be a positive integer."
                )
            if rank in seen_ranks:
                raise self._response_error(
                    "Prediction API returned a malformed response: "
                    f"predictions[{index}].rank duplicates rank {rank}."
                )
            seen_ranks.add(rank)

            smiles = prediction.get("smiles")
            if not isinstance(smiles, str) or not smiles.strip():
                raise self._response_error(
                    "Prediction API returned a malformed response: "
                    f"predictions[{index}].smiles must be a non-empty string."
                )

            score = prediction.get("score")
            if isinstance(score, bool) or not isinstance(score, (int, float)):
                raise self._response_error(
                    "Prediction API returned a malformed response: "
                    f"predictions[{index}].score must be a finite number."
                )
            try:
                finite = math.isfinite(float(score))
            except (OverflowError, TypeError, ValueError):
                finite = False
            if not finite:
                raise self._response_error(
                    "Prediction API returned a malformed response: "
                    f"predictions[{index}].score must be a finite number."
                )

            candidates.append(
                {
                    "model_rank": rank,
                    "smiles": smiles,
                    "model_score": score,
                }
            )

        model = data.get("model")
        if model is not None and not isinstance(model, str):
            raise self._response_error(
                "Prediction API returned a malformed response: "
                "model must be a string or null."
            )
        task = data.get("task")
        if task is not None and not isinstance(task, str):
            raise self._response_error(
                "Prediction API returned a malformed response: "
                "task must be a string or null."
            )

        return {
            "success": True,
            "model": model,
            "task": task,
            "candidates": candidates,
            "metadata": {"candidate_count": len(candidates)},
        }

    def normalize_response(self, data: Any) -> dict[str, Any]:
        """Return a normalized success or structured failure envelope."""
        try:
            return self.parse_response(data)
        except PredictionAPIError as error:
            return self._failure_result(error, data)

    # ------------------------------------------------------------------
    # Prediction
    # ------------------------------------------------------------------

    def _post_payload(
        self, payload: dict[str, Any]
    ) -> tuple[Any, int | None]:
        response: Any = None
        status_code: int | None = None
        try:
            response = self.session.post(
                self.predict_endpoint,
                json=payload,
                timeout=self.timeout,
            )
            raw_status = getattr(response, "status_code", None)
            status_code = (
                raw_status if isinstance(raw_status, int) else None
            )
            raise_for_status = getattr(response, "raise_for_status", None)
            if callable(raise_for_status):
                raise_for_status()
            else:
                if status_code is not None and status_code >= 400:
                    raise RequestsHTTPError(
                        f"HTTP {status_code}", response=response
                    )
        except requests.Timeout as error:
            raise PredictionTimeoutError("Prediction API timed out.") from error
        except TimeoutError as error:
            raise PredictionTimeoutError("Prediction API timed out.") from error
        except requests.HTTPError as error:
            response_obj = getattr(error, "response", None)
            if response_obj is None:
                response_obj = response
            error_status = getattr(
                response_obj, "status_code", status_code
            )
            message = (
                f"Prediction API returned HTTP {error_status}."
                if error_status is not None
                else "Prediction API returned an HTTP error."
            )
            raise ReactionT5v2HTTPError(
                message,
                status_code=(
                    error_status if isinstance(error_status, int) else None
                ),
            ) from error
        except requests.ConnectionError as error:
            raise PredictionConnectionError(
                "Prediction API request failed."
            ) from error
        except ConnectionError as error:
            raise PredictionConnectionError(
                "Prediction API request failed."
            ) from error
        except requests.RequestException as error:
            raise PredictionConnectionError(
                "Prediction API request failed."
            ) from error
        except OSError as error:
            raise PredictionConnectionError(
                "Prediction API request failed."
            ) from error

        json_method = getattr(response, "json", None)
        if not callable(json_method):
            raise ReactionT5v2ResponseError(
                "Prediction API returned an invalid JSON response.",
                error_type="invalid_json",
                status_code=status_code,
            )
        try:
            data = json_method()
        except (ValueError, TypeError, AttributeError) as error:
            raise ReactionT5v2ResponseError(
                "Prediction API returned an invalid JSON response.",
                error_type="invalid_json",
                status_code=status_code,
            ) from error
        return data, status_code

    def _log_prediction_outcome(
        self,
        *,
        outcome: str,
        started: float,
        status_code: int | None,
        candidate_count: int,
        error_type: str | None = None,
        detail: str | None = None,
    ) -> None:
        extra: dict[str, Any] = {
            "endpoint": _safe_endpoint_identifier(self.predict_endpoint),
            "route": "/predict/forward",
            "method": "POST",
            "outcome": outcome,
            "duration_ms": round(
                (time.perf_counter() - started) * 1000, 2
            ),
            "candidate_count": candidate_count,
        }
        if status_code is not None:
            extra["status_code"] = status_code
        if error_type:
            extra["error_type"] = error_type
        if detail:
            extra["detail"] = detail
        if outcome == "success":
            logger.info("reaction_t5v2_request_completed", extra=extra)
        else:
            logger.warning("reaction_t5v2_request_failed", extra=extra)

    def predict_or_raise(
        self,
        reactant: Any = None,
        reagent: Any = "",
        *,
        reactants: Any = None,
        conditions: Any = None,
        num_beams: int | None = None,
        num_return_sequences: int | None = None,
        **_: Any,
    ) -> dict[str, Any]:
        """Call ``POST /predict/forward`` and return normalized candidates.

        Any extra keyword arguments (for example ``retrieved_context``) are
        accepted for caller convenience but are intentionally ignored and never
        sent to the model service.
        """
        if reactant is None and reactants is not None:
            reactant = reactants
        if conditions is not None:
            reagent = conditions
        started = time.perf_counter()
        try:
            payload = self.build_payload(
                reactant,
                reagent,
                num_beams=num_beams,
                num_return_sequences=num_return_sequences,
            )
        except (TypeError, ValueError) as error:
            # The request is never sent; log only the static validation reason,
            # never the reactant, reagent, or caller payload.
            self._log_prediction_outcome(
                outcome="validation_error",
                started=started,
                status_code=None,
                candidate_count=0,
                error_type="validation_error",
                detail=str(error),
            )
            raise

        status_code: int | None = None
        try:
            data, status_code = self._post_payload(payload)
            result = self.parse_response(data)
        except PredictionAPIError as error:
            if error.status_code is not None:
                status_code = error.status_code
            # Error messages are schema/status descriptions and never include
            # the response body, request reactant, reagent, RAG context, API
            # keys, or document contents.
            self._log_prediction_outcome(
                outcome=error.error_type,
                started=started,
                status_code=status_code,
                candidate_count=0,
                error_type=error.error_type,
                detail=error.message,
            )
            raise

        self._log_prediction_outcome(
            outcome="success",
            started=started,
            status_code=status_code,
            candidate_count=len(result.get("candidates", [])),
        )
        return result

    def predict_forward(
        self,
        reactant: Any = None,
        reagent: Any = "",
        *,
        reactants: Any = None,
        conditions: Any = None,
        num_beams: int | None = None,
        num_return_sequences: int | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Call ``POST /predict/forward`` and always return an envelope.

        Success returns the normalized candidate payload. Malformed responses,
        HTTP errors, timeouts, connection failures, and argument validation
        failures return a structured ``success: False`` envelope with an
        ``error`` dictionary instead of raising.
        """
        try:
            return self.predict_or_raise(
                reactant,
                reagent,
                reactants=reactants,
                conditions=conditions,
                num_beams=num_beams,
                num_return_sequences=num_return_sequences,
                **kwargs,
            )
        except PredictionAPIError as error:
            return self._failure_result(error)
        except (TypeError, ValueError) as error:
            structured = ReactionT5v2ResponseError(
                str(error), error_type="validation_error"
            )
            return self._failure_result(structured)

    # Supported aliases for the prediction entry point.
    predict = predict_forward
    predict_candidates = predict_forward
    forward = predict_forward
