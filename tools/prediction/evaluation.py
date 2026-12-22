"""Live and golden-dataset evaluation harness for ReactionT5v2.

This module is intentionally separate from unit-test fixtures. It only runs
against an operator-provided ReactionT5v2 base URL (for example
``http://<MODEL_HOST>:8000``) and never assumes a model service is available.

The harness records the exact HTTP request/response exchanges, runs the
production ``ReactionPredictor`` validation/deduplication/selection path for
the golden dataset, and computes evaluation metrics with explicit definitions.

Raw ``model_score`` values are beam scores. They are preserved verbatim and
are never treated as calibrated probabilities or confidence.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import socket
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlsplit, urlunsplit

import requests

from tools.prediction.Rxn_predict_tool import (
    PredictionAPIError,
    ReactionPredictor,
)
from tools.prediction.reaction_t5v2_adapter import ReactionT5v2Adapter


ROOT = Path(__file__).resolve().parents[2]
DEFAULT_GOLDEN_DATASET = ROOT / "tests" / "golden_dataset" / "reactions.json"
DEFAULT_OUTPUT_DIR = ROOT / "test-results" / "reaction_t5v2_evaluation"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def canonicalize_smiles(smiles: Any) -> str | None:
    """Return RDKit canonical isomeric SMILES, or None for invalid input."""
    if not isinstance(smiles, str) or not smiles.strip():
        return None
    from rdkit import Chem

    mol = Chem.MolFromSmiles(smiles)
    if mol is None:
        return None
    return Chem.MolToSmiles(mol, isomericSmiles=True)


def sanitize_endpoint(url: Any) -> str:
    """Return a display-safe endpoint with credentials/query/fragment removed."""
    raw = str(url or "").strip()
    try:
        parts = urlsplit(raw)
    except ValueError:
        return raw.split("?", 1)[0]
    if not parts.scheme or not parts.hostname:
        return raw.split("?", 1)[0]
    host = parts.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        port = None
    netloc = host + (f":{port}" if port is not None else "")
    path = parts.path.rstrip("/")
    return urlunsplit((parts.scheme, netloc, path, "", ""))


def validate_endpoint(endpoint: Any) -> str:
    """Validate and normalize the user-provided model base URL.

    Credentials embedded in the URL, query strings, and fragments are
    rejected so they can never leak into saved evaluation artifacts.
    """
    raw = str(endpoint or "").strip()
    if not raw:
        raise ValueError(
            "ReactionT5v2 endpoint is required, for example "
            "http://<MODEL_HOST>:8000"
        )
    parts = urlsplit(raw)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise ValueError(
            "ReactionT5v2 endpoint must be an http(s) base URL, for example "
            "http://<MODEL_HOST>:8000"
        )
    if parts.username is not None or parts.password is not None:
        raise ValueError(
            "ReactionT5v2 endpoint must not contain embedded credentials."
        )
    if parts.query or parts.fragment:
        raise ValueError(
            "ReactionT5v2 endpoint must be a base URL without query or "
            "fragment."
        )
    # Accessing ``port`` validates malformed ports such as ":abc".
    try:
        parts.port
    except ValueError as error:
        raise ValueError("ReactionT5v2 endpoint has an invalid port.") from error
    return raw.rstrip("/")


@contextmanager
def _temporary_env(overrides: dict[str, str]) -> Iterator[None]:
    previous = {key: os.environ.get(key) for key in overrides}
    try:
        os.environ.update(overrides)
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


class RecordingSession(requests.Session):
    """Real requests session that captures raw HTTP exchanges.

    Only the method, sanitized URL, JSON request body, timeout, status code,
    response body, and transport error are recorded. Request headers (which
    could contain authorization material) and cookies are never saved.
    """

    def __init__(self) -> None:
        super().__init__()
        self.exchanges: list[dict[str, Any]] = []

    @staticmethod
    def _response_payload(response: Any) -> tuple[Any, str | None]:
        try:
            payload = response.json()
        except (ValueError, TypeError, AttributeError):
            payload = None
        else:
            return payload, None
        try:
            text = response.text
        except Exception:
            text = None
        if isinstance(text, str):
            return None, text[:4000]
        return None, None

    def _record(
        self,
        method: str,
        url: str,
        kwargs: dict[str, Any],
        started: float,
        *,
        response: Any = None,
        error: Exception | None = None,
    ) -> None:
        response_json: Any = None
        response_text_preview: str | None = None
        if response is not None:
            response_json, response_text_preview = self._response_payload(response)
        exchange: dict[str, Any] = {
            "method": method,
            "url": sanitize_endpoint(url),
            "request_json": kwargs.get("json"),
            "timeout_seconds": kwargs.get("timeout"),
            "status_code": (
                getattr(response, "status_code", None)
                if response is not None
                else None
            ),
            "response_json": response_json,
            "response_text_preview": response_text_preview,
            "error_type": type(error).__name__ if error is not None else None,
            "error_message": str(error) if error is not None else None,
            "duration_ms": round((time.perf_counter() - started) * 1000, 2),
        }
        self.exchanges.append(exchange)

    def get(self, url: str, **kwargs: Any) -> requests.Response:
        started = time.perf_counter()
        try:
            response = super().get(url, **kwargs)
        except Exception as error:
            self._record("GET", url, kwargs, started, error=error)
            raise
        self._record("GET", url, kwargs, started, response=response)
        return response

    def post(self, url: str, **kwargs: Any) -> requests.Response:
        started = time.perf_counter()
        try:
            response = super().post(url, **kwargs)
        except Exception as error:
            self._record("POST", url, kwargs, started, error=error)
            raise
        self._record("POST", url, kwargs, started, response=response)
        return response


def _run_health_check(endpoint: str, timeout: float) -> dict[str, Any]:
    recording = RecordingSession()
    adapter = ReactionT5v2Adapter(
        endpoint=endpoint,
        timeout=timeout,
        session=RecordingSession(),
        health_session=recording,
    )
    try:
        healthy = adapter.check_health(timeout=min(timeout, 30.0))
    finally:
        adapter.close()
    return {
        "endpoint": sanitize_endpoint(endpoint),
        "health_url": f"{endpoint}/health",
        "healthy": bool(healthy),
        "exchanges": recording.exchanges,
    }


def _run_prediction_request(
    request: dict[str, Any],
    *,
    endpoint: str,
    timeout: float,
    num_beams: int,
    num_return_sequences: int,
) -> dict[str, Any]:
    """Run one request through the production ReactionPredictor/validation path."""
    exchanges: list[dict[str, Any]] = []
    result: dict[str, Any] | None = None
    metadata: dict[str, Any] | None = None
    error_info: dict[str, Any] | None = None

    env_overrides = {
        "REACTION_T5V2_ENDPOINT": endpoint,
        "REACTION_T5V2_TIMEOUT": str(timeout),
        "REACTION_T5V2_NUM_BEAMS": str(num_beams),
        "REACTION_T5V2_NUM_RETURN_SEQUENCES": str(num_return_sequences),
    }
    with _temporary_env(env_overrides):
        predictor = ReactionPredictor(request)
        recording = RecordingSession()
        predictor.session = recording
        predictor.health_session = recording
        try:
            try:
                result = predictor.predict()
                raw_metadata = result.get("prediction_metadata")
                if isinstance(raw_metadata, dict):
                    metadata = raw_metadata
            except PredictionAPIError as error:
                error_info = {
                    "type": type(error).__name__,
                    "error_type": getattr(error, "error_type", "api_error"),
                    "status_code": getattr(error, "status_code", None),
                    "message": getattr(error, "message", str(error)),
                }
                details = getattr(error, "details", None) or {}
                candidate_metadata = details.get("prediction_metadata")
                if isinstance(candidate_metadata, dict):
                    metadata = candidate_metadata
            except Exception as error:  # pragma: no cover - defensive boundary
                error_info = {
                    "type": type(error).__name__,
                    "error_type": "unexpected_error",
                    "status_code": None,
                    "message": str(error),
                }
        finally:
            exchanges = list(recording.exchanges)
            predictor.close()

    return {
        "result": result,
        "metadata": metadata,
        "error": error_info,
        "exchanges": exchanges,
    }


def _raw_predictions_from_exchanges(
    exchanges: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    for exchange in reversed(exchanges):
        if not exchange.get("url", "").endswith("/predict/forward"):
            continue
        body = exchange.get("response_json")
        if isinstance(body, dict) and isinstance(body.get("predictions"), list):
            return [
                item
                for item in body["predictions"]
                if isinstance(item, dict)
            ]
    return []


def _is_positive_int(value: Any) -> bool:
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and value >= 1
    )


def _is_finite_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value))
    except (OverflowError, TypeError, ValueError):
        return False


def _evaluate_validation_metadata(
    metadata: Any,
    *,
    prediction: Any = None,
    raw_predictions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Check validation/dedup/selection metadata consistency."""
    checks: list[dict[str, Any]] = []

    def add(name: str, passed: bool, detail: str = "") -> None:
        checks.append({"name": name, "passed": bool(passed), "detail": detail})

    if not isinstance(metadata, dict):
        add("metadata_present", False, "prediction metadata is missing")
        return {
            "passed": False,
            "checks": checks,
            "candidates": [],
            "candidate_validation": None,
        }

    candidate_validation = metadata.get("candidate_validation")
    candidates = metadata.get("candidates")
    add(
        "candidate_validation_present",
        isinstance(candidate_validation, dict),
        "candidate_validation metadata must be present",
    )
    add(
        "candidates_list_present",
        isinstance(candidates, list) and bool(candidates),
        "candidate audit list must be present and non-empty",
    )
    if not isinstance(candidates, list):
        candidates = []
    if not isinstance(candidate_validation, dict):
        candidate_validation = {}

    rows = [row for row in candidates if isinstance(row, dict)]
    add(
        "all_candidates_are_objects",
        len(rows) == len(candidates),
        f"{len(rows)}/{len(candidates)} candidates are objects",
    )
    if raw_predictions is not None:
        add(
            "all_generated_candidates_retained",
            len(rows) == len(raw_predictions),
            f"metadata rows={len(rows)}, raw candidates={len(raw_predictions)}",
        )
        raw_pairs = [
            (row.get("model_rank"), row.get("model_score"))
            for row in rows
        ]
        # Compare rank/score preservation against raw predictions by rank.
        raw_by_rank = {
            item.get("rank"): item.get("score")
            for item in raw_predictions
            if isinstance(item, dict) and _is_positive_int(item.get("rank"))
        }
        preserved = all(
            rank in raw_by_rank and score == raw_by_rank[rank]
            for rank, score in raw_pairs
        )
        add(
            "rank_and_raw_score_preserved",
            preserved,
            "metadata ranks and raw model scores must match raw HTTP response",
        )
        add(
            "candidate_ranks_unique_positive",
            len(
                {
                    row.get("model_rank")
                    for row in rows
                    if _is_positive_int(row.get("model_rank"))
                }
            )
            == len(rows),
            "all candidate model_rank values must be unique positive integers",
        )

    metadata_well_formed = all(
        isinstance(row.get("chemical_valid"), bool)
        and isinstance(row.get("rejected"), bool)
        and "rejection_reason" in row
        and "canonical_smiles" in row
        and isinstance(row.get("validation_results"), dict)
        and _is_positive_int(row.get("model_rank"))
        and _is_finite_number(row.get("model_score"))
        for row in rows
    )
    add(
        "candidate_validation_fields_present",
        bool(rows) and metadata_well_formed,
        "every candidate must carry validity/rejection/canonical fields",
    )

    valid_rows = [row for row in rows if row.get("chemical_valid") is True]
    selected_rank = candidate_validation.get(
        "selected_model_rank", metadata.get("selected_model_rank")
    )
    selected_smiles = candidate_validation.get(
        "selected_smiles", metadata.get("selected_smiles")
    )
    selected_canonical = candidate_validation.get(
        "selected_canonical_smiles",
        metadata.get("selected_canonical_smiles"),
    )
    no_valid = candidate_validation.get("no_valid_candidate")
    selected_rows = [
        row for row in rows if row.get("model_rank") == selected_rank
    ]
    add(
        "no_valid_flag_is_consistent",
        isinstance(no_valid, bool)
        and no_valid == (selected_rank is None),
        "no_valid_candidate must agree with selected_model_rank presence",
    )

    if selected_rank is None:
        add(
            "no_rejected_candidate_selected",
            no_valid is True
            and selected_rows == []
            and selected_smiles is None
            and selected_canonical is None,
            "when no valid candidate exists, no candidate may be selected",
        )
    else:
        add(
            "selected_rank_unique_in_metadata",
            len(selected_rows) == 1,
            f"selected rank {selected_rank!r} matched {len(selected_rows)} rows",
        )
        selected_row = selected_rows[0] if selected_rows else None
        add(
            "selected_candidate_is_valid_nonrejected",
            bool(
                selected_row
                and selected_row.get("chemical_valid") is True
                and selected_row.get("rejected") is False
                and not selected_row.get("rejection_reason")
                and selected_row.get("is_duplicate") is False
            ),
            "selected candidate must be chemically valid, non-rejected, "
            "and non-duplicate",
        )
        if selected_row is not None:
            add(
                "selected_smiles_matches_prediction",
                selected_row.get("smiles") == selected_smiles
                and (prediction is None or selected_smiles == prediction),
                "selected_smiles metadata and selected row must match prediction",
            )
            add(
                "selected_canonical_matches_row",
                selected_row.get("canonical_smiles") == selected_canonical,
                "selected_canonical_smiles must match the selected row",
            )
        lowest_valid_rank = (
            min(row.get("model_rank") for row in valid_rows)
            if valid_rows
            else None
        )
        add(
            "selected_is_lowest_rank_valid",
            selected_rank == lowest_valid_rank,
            f"selected={selected_rank!r}, lowest valid={lowest_valid_rank!r}",
        )

    duplicates = [row for row in rows if row.get("is_duplicate") is True]
    duplicate_groups = candidate_validation.get("duplicate_groups")
    groups_ok = isinstance(duplicate_groups, dict)
    if groups_ok:
        group_ranks_all = {
            rank
            for ranks in duplicate_groups.values()
            if isinstance(ranks, list)
            for rank in ranks
        }
        for row in duplicates:
            leader = row.get("duplicate_of_rank")
            canonical = row.get("canonical_smiles")
            group_ranks = duplicate_groups.get(canonical)
            if (
                not _is_positive_int(leader)
                or leader == row.get("model_rank")
                or not isinstance(group_ranks, list)
                or row.get("model_rank") not in group_ranks
            ):
                groups_ok = False
                break
        if groups_ok:
            for row in rows:
                if (
                    row.get("is_duplicate") is False
                    and row.get("model_rank") in group_ranks_all
                ):
                    groups_ok = False
                    break
    add(
        "duplicate_metadata_consistent",
        groups_ok,
        "duplicate candidates must point to a leader and appear in groups",
    )

    passed = all(check["passed"] for check in checks)
    return {
        "passed": passed,
        "checks": checks,
        "candidates": rows,
        "candidate_validation": candidate_validation,
    }


def _silent_handler():
    class SilentHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length > 0:
                    self.rfile.read(length)
            except Exception:
                pass
            time.sleep(1.0)
            try:
                body = b'{"predictions": []}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except OSError:
                pass

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    return SilentHandler


class _SilentServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _local_reset_server() -> tuple[socket.socket, threading.Thread, int]:
    """Start a loopback TCP listener that accepts and aborts a connection.

    A plain closed port can be silently dropped by host firewalls, which
    surfaces as a timeout rather than a connection error. Accepting and
    immediately closing the socket deterministically produces a transport
    connection error for the adapter contract check.
    """
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = int(listener.getsockname()[1])

    def _reset() -> None:
        try:
            connection, _ = listener.accept()
            connection.close()
        except OSError:
            pass

    thread = threading.Thread(target=_reset, daemon=True)
    thread.start()
    return listener, thread, port


def run_transport_checks(timeout: float = 2.0) -> dict[str, Any]:
    """Verify structured connection-error and timeout handling on loopback.

    These checks validate adapter transport semantics against a local
    connection-reset socket and a silent local HTTP server. They do not
    exercise the operator-provided model endpoint and are not model-quality
    evaluations.
    """
    reset_listener, reset_thread, connection_port = _local_reset_server()
    connection_adapter = ReactionT5v2Adapter(
        endpoint=f"http://127.0.0.1:{connection_port}",
        timeout=min(max(timeout, 0.1), 2.0),
        session=requests.Session(),
        health_session=requests.Session(),
    )
    try:
        connection_result = connection_adapter.predict_forward("CCO")
    finally:
        connection_adapter.close()
        reset_thread.join(timeout=2)
        try:
            reset_listener.close()
        except OSError:
            pass

    timeout_seconds = 0.2
    server = _SilentServer(("127.0.0.1", 0), _silent_handler())
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.05},
        daemon=True,
    )
    thread.start()
    timeout_adapter = ReactionT5v2Adapter(
        endpoint=f"http://127.0.0.1:{server.server_address[1]}",
        timeout=timeout_seconds,
        session=requests.Session(),
        health_session=requests.Session(),
    )
    try:
        timeout_result = timeout_adapter.predict_forward("CCO")
    finally:
        timeout_adapter.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    connection_ok = bool(
        isinstance(connection_result, dict)
        and connection_result.get("success") is False
        and isinstance(connection_result.get("error"), dict)
        and connection_result["error"].get("type") == "connection_error"
    )
    timeout_ok = bool(
        isinstance(timeout_result, dict)
        and timeout_result.get("success") is False
        and isinstance(timeout_result.get("error"), dict)
        and timeout_result["error"].get("type") == "timeout"
    )
    return {
        "scope": "local_loopback_transport_semantics",
        "actual_model_endpoint_used": False,
        "note": (
            "Connection-error and timeout checks use loopback endpoints to "
            "validate structured transport errors; they are not model-quality "
            "evaluations."
        ),
        "connection_error": {
            "passed": connection_ok,
            "result": connection_result,
        },
        "timeout": {
            "passed": timeout_ok,
            "result": timeout_result,
        },
        "passed": connection_ok and timeout_ok,
    }


def run_live_checks(
    endpoint: str,
    *,
    timeout: float = 120.0,
    num_beams: int = 5,
    num_return_sequences: int = 5,
) -> dict[str, Any]:
    """Run /health and representative /predict/forward contract checks."""
    normalized_endpoint = validate_endpoint(endpoint)
    health = _run_health_check(normalized_endpoint, timeout)
    checks: list[dict[str, Any]] = []
    health_exchange = (
        health["exchanges"][-1] if health["exchanges"] else None
    )
    checks.append(
        {
            "name": "health_endpoint_ok",
            "passed": bool(health["healthy"]),
            "detail": (
                f"GET /health status="
                f"{(health_exchange or {}).get('status_code')!r}"
            ),
        }
    )

    representative_request = {
        "canonical_smiles": "CCO",
        "original_smiles": "CCO",
        "conditions": {"reagent": "PCC"},
        "mechanism": None,
    }
    prediction_run: dict[str, Any] | None = None
    validation_evaluation: dict[str, Any] = {
        "passed": False,
        "checks": [],
        "candidates": [],
        "candidate_validation": None,
    }
    raw_predictions: list[dict[str, Any]] = []

    if health["healthy"]:
        prediction_run = _run_prediction_request(
            representative_request,
            endpoint=normalized_endpoint,
            timeout=timeout,
            num_beams=num_beams,
            num_return_sequences=num_return_sequences,
        )
        raw_predictions = _raw_predictions_from_exchanges(
            prediction_run["exchanges"]
        )
        post_exchange = next(
            (
                exchange
                for exchange in reversed(prediction_run["exchanges"])
                if exchange.get("url", "").endswith("/predict/forward")
            ),
            None,
        )
        payload = (post_exchange or {}).get("request_json") or {}
        checks.append(
            {
                "name": "predict_forward_http_ok",
                "passed": bool(
                    post_exchange
                    and post_exchange.get("status_code") == 200
                    and isinstance(post_exchange.get("response_json"), dict)
                ),
                "detail": (
                    "POST /predict/forward status="
                    f"{(post_exchange or {}).get('status_code')!r}"
                ),
            }
        )
        checks.append(
            {
                "name": "predict_forward_request_contract",
                "passed": bool(
                    set(payload)
                    == {
                        "reactant",
                        "reagent",
                        "num_beams",
                        "num_return_sequences",
                    }
                    and payload.get("reactant") == "CCO"
                    and payload.get("reagent") == "PCC"
                    and payload.get("num_beams") == num_beams
                    and payload.get("num_return_sequences")
                    == num_return_sequences
                ),
                "detail": f"payload keys={sorted(payload)}",
            }
        )
        checks.append(
            {
                "name": "multiple_candidates_returned",
                "passed": len(raw_predictions) >= 2,
                "detail": f"raw candidate count={len(raw_predictions)}",
            }
        )
        result = prediction_run.get("result")
        metadata = prediction_run.get("metadata")
        raw_match_ok = bool(
            raw_predictions
            and all(
                _is_positive_int(item.get("rank"))
                and isinstance(item.get("smiles"), str)
                and bool(item.get("smiles", "").strip())
                and _is_finite_number(item.get("score"))
                for item in raw_predictions
            )
            and len({item.get("rank") for item in raw_predictions})
            == len(raw_predictions)
        )
        candidates = (
            metadata.get("candidates") if isinstance(metadata, dict) else None
        )
        normalized_match_ok = bool(
            isinstance(candidates, list)
            and len(candidates) == len(raw_predictions)
            and all(
                isinstance(row, dict)
                and row.get("model_rank") == raw.get("rank")
                and row.get("model_score") == raw.get("score")
                and row.get("smiles") == raw.get("smiles")
                for row, raw in zip(candidates, raw_predictions)
            )
        )
        prediction = result.get("prediction") if isinstance(result, dict) else None
        confidence = (
            result.get("confidence") if isinstance(result, dict) else "missing"
        )
        checks.append(
            {
                "name": "rank_and_raw_score_extraction",
                "passed": bool(
                    raw_match_ok
                    and normalized_match_ok
                    and confidence is None
                ),
                "detail": (
                    "raw ranks/scores preserved; model scores are beam scores, "
                    "not calibrated confidence"
                ),
            }
        )

        validation_evaluation = _evaluate_validation_metadata(
            metadata,
            prediction=prediction,
            raw_predictions=raw_predictions,
        )
        checks.append(
            {
                "name": "validation_dedup_selection_metadata_consistent",
                "passed": bool(validation_evaluation["passed"]),
                "detail": "; ".join(
                    f"{item['name']}={'ok' if item['passed'] else 'FAIL'}"
                    for item in validation_evaluation["checks"]
                    if not item["passed"]
                )
                or "all validation metadata checks passed",
            }
        )
        checks.append(
            {
                "name": "selected_prediction_returned",
                "passed": bool(
                    isinstance(prediction, str)
                    and prediction
                    and isinstance(metadata, dict)
                    and metadata.get("selected_model_rank") is not None
                    and metadata.get("selected_smiles") == prediction
                ),
                "detail": f"prediction={prediction!r}",
            }
        )
    else:
        checks.append(
            {
                "name": "predict_forward_http_ok",
                "passed": False,
                "detail": "not attempted because GET /health failed",
            }
        )
        checks.append(
            {
                "name": "multiple_candidates_returned",
                "passed": False,
                "detail": "not attempted because GET /health failed",
            }
        )
        checks.append(
            {
                "name": "rank_and_raw_score_extraction",
                "passed": False,
                "detail": "not attempted because GET /health failed",
            }
        )
        checks.append(
            {
                "name": "validation_dedup_selection_metadata_consistent",
                "passed": False,
                "detail": "not attempted because GET /health failed",
            }
        )
        checks.append(
            {
                "name": "selected_prediction_returned",
                "passed": False,
                "detail": "not attempted because GET /health failed",
            }
        )

    endpoint_reachable = bool(
        health["healthy"]
        or any(
            exchange.get("status_code") is not None
            for exchange in health["exchanges"]
        )
    )
    return {
        "endpoint": sanitize_endpoint(normalized_endpoint),
        "endpoint_includes_credentials": False,
        "health": health,
        "representative_request": representative_request,
        "raw_predictions": raw_predictions,
        "prediction_run": prediction_run,
        "validation_evaluation": validation_evaluation,
        "checks": checks,
        "passed": all(check["passed"] for check in checks),
        "endpoint_reachable": endpoint_reachable,
    }


def load_golden_dataset(dataset_path: Path | str) -> list[dict[str, Any]]:
    path = Path(dataset_path)
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError("Golden dataset must be a JSON list of records.")
    return [record for record in data if isinstance(record, dict)]


def _golden_reactants(record: dict[str, Any]) -> str:
    canonical = record.get("canonical_reactant_smiles")
    if isinstance(canonical, list) and canonical:
        fragments = [str(item).strip() for item in canonical if str(item).strip()]
        if fragments:
            return ".".join(fragments)
    raw = record.get("reactant_smiles")
    if isinstance(raw, list) and raw:
        fragments = [str(item).strip() for item in raw if str(item).strip()]
        if fragments:
            return ".".join(fragments)
    raise ValueError(
        f"Golden record {record.get('reaction_id')!r} has no reactant SMILES."
    )


def golden_conditions(record: dict[str, Any]) -> dict[str, Any]:
    conditions: dict[str, Any] = {}
    for key, condition_key in (
        ("reagents", "reagents"),
        ("catalysts", "catalysts"),
        ("solvents", "solvents"),
    ):
        values = record.get(key)
        if isinstance(values, list) and values:
            conditions[condition_key] = list(values)
    raw_conditions = record.get("conditions")
    if isinstance(raw_conditions, dict):
        temperature = raw_conditions.get("temperature")
        if isinstance(temperature, str) and temperature.strip():
            conditions["temperature"] = temperature.strip()
    return conditions


def build_golden_request(record: dict[str, Any]) -> dict[str, Any]:
    reactants = _golden_reactants(record)
    return {
        "canonical_smiles": reactants,
        "original_smiles": reactants,
        "conditions": golden_conditions(record),
        "mechanism": None,
        "metadata": {
            "reaction_id": record.get("reaction_id"),
            "reaction_class": record.get("reaction_type"),
            "source": record.get("source_reference"),
        },
    }


def _rank_sort_key(row: dict[str, Any]) -> tuple[int, int]:
    rank = row.get("model_rank")
    if _is_positive_int(rank):
        return (0, rank)
    return (1, 0)


def evaluate_record_result(
    record: dict[str, Any],
    *,
    prediction: Any,
    metadata: Any,
    error: Any,
    top_k: int,
) -> dict[str, Any]:
    """Compute per-record metrics from a prediction result/metadata."""
    expected_canonical = (
        record.get("canonical_product_smiles")
        or canonicalize_smiles(record.get("product_smiles"))
    )
    rows = (
        metadata.get("candidates")
        if isinstance(metadata, dict)
        and isinstance(metadata.get("candidates"), list)
        else []
    )
    rows = [row for row in rows if isinstance(row, dict)]
    rows.sort(key=_rank_sort_key)

    total_candidates = len(rows)
    chemical_valid_count = sum(
        1 for row in rows if row.get("chemical_valid") is True
    )
    invalid_count = total_candidates - chemical_valid_count
    duplicate_count = sum(
        1 for row in rows if row.get("is_duplicate") is True
    )
    reactant_duplicate_count = sum(
        1
        for row in rows
        if isinstance(row.get("validation_results"), dict)
        and row["validation_results"].get("is_reactant_duplicate") is True
    )

    def matches_expected(row: dict[str, Any]) -> bool:
        if not expected_canonical:
            return False
        canonical = row.get("canonical_smiles")
        if not isinstance(canonical, str) or not canonical:
            canonical = canonicalize_smiles(row.get("smiles"))
        return canonical == expected_canonical

    match_flags = [matches_expected(row) for row in rows]
    top_flags: dict[str, bool] = {}
    for k in (1, 3, 5, top_k):
        top_flags[str(k)] = any(match_flags[:k])
    top_k_match = any(match_flags[:top_k])

    selected_rank = (
        metadata.get("selected_model_rank") if isinstance(metadata, dict) else None
    )
    selected_canonical = None
    selected_row = None
    if selected_rank is not None:
        selected_row = next(
            (row for row in rows if row.get("model_rank") == selected_rank),
            None,
        )
        if selected_row is not None:
            selected_canonical = selected_row.get("canonical_smiles")
        if not selected_canonical and isinstance(metadata, dict):
            selected_canonical = metadata.get("selected_canonical_smiles")
    if not selected_canonical and isinstance(prediction, str):
        selected_canonical = canonicalize_smiles(prediction)

    selected_is_valid = bool(
        selected_row is not None
        and selected_row.get("chemical_valid") is True
        and selected_row.get("rejected") is False
        and selected_row.get("is_duplicate") is False
    )
    exact_product_match = bool(
        isinstance(prediction, str)
        and isinstance(record.get("product_smiles"), str)
        and prediction == record.get("product_smiles")
    )
    canonical_smiles_match = bool(
        expected_canonical
        and selected_canonical == expected_canonical
        and isinstance(prediction, str)
        and prediction
    )
    correct_selection = bool(
        selected_is_valid
        and expected_canonical
        and selected_canonical == expected_canonical
    )

    if error:
        candidate_validation = (
            metadata.get("candidate_validation")
            if isinstance(metadata, dict)
            else None
        )
        explicit_no_valid = bool(
            isinstance(candidate_validation, dict)
            and candidate_validation.get("no_valid_candidate") is True
        )
        implicit_no_valid = bool(
            rows
            and selected_rank is None
            and all(row.get("chemical_valid") is not True for row in rows)
        )
        if explicit_no_valid or implicit_no_valid:
            status = "no_valid_candidate"
        else:
            status = "model_error"
    elif isinstance(prediction, str) and prediction:
        status = "predicted"
    else:
        status = "no_prediction"

    return {
        "reaction_id": record.get("reaction_id"),
        "reaction_class": record.get("reaction_type"),
        "requires_manual_verification": bool(
            record.get("requires_manual_verification")
        ),
        "expected_product_smiles": record.get("product_smiles"),
        "expected_canonical_product_smiles": expected_canonical,
        "status": status,
        "prediction": prediction,
        "selected_canonical_smiles": selected_canonical,
        "selected_model_rank": selected_rank,
        "selected_model_score_raw": (
            selected_row.get("model_score") if selected_row is not None else None
        ),
        "exact_product_match": exact_product_match,
        "canonical_smiles_match": canonical_smiles_match,
        "top_1_match": top_flags.get("1", False),
        "top_3_match": top_flags.get("3", False),
        "top_5_match": top_flags.get("5", False),
        "top_k_match": top_k_match,
        "top_k_value": top_k,
        "correct_selection": correct_selection,
        "selected_candidate_valid_nonrejected": selected_is_valid,
        "candidate_counts": {
            "total": total_candidates,
            "chemical_valid": chemical_valid_count,
            "invalid": invalid_count,
            "duplicate": duplicate_count,
            "reactant_duplicate": reactant_duplicate_count,
        },
        "error": error,
    }


def compute_golden_metrics(
    record_results: list[dict[str, Any]],
    *,
    top_k: int,
) -> dict[str, Any]:
    total_records = len(record_results)
    total_candidates = sum(
        result["candidate_counts"]["total"] for result in record_results
    )
    chemical_valid = sum(
        result["candidate_counts"]["chemical_valid"]
        for result in record_results
    )
    invalid = sum(
        result["candidate_counts"]["invalid"] for result in record_results
    )
    duplicates = sum(
        result["candidate_counts"]["duplicate"] for result in record_results
    )
    reactant_duplicates = sum(
        result["candidate_counts"]["reactant_duplicate"]
        for result in record_results
    )
    exact_count = sum(
        1 for result in record_results if result["exact_product_match"]
    )
    canonical_count = sum(
        1 for result in record_results if result["canonical_smiles_match"]
    )
    top1_count = sum(1 for result in record_results if result["top_1_match"])
    top3_count = sum(1 for result in record_results if result["top_3_match"])
    top5_count = sum(1 for result in record_results if result["top_5_match"])
    topk_count = sum(1 for result in record_results if result["top_k_match"])
    correct_selection_count = sum(
        1 for result in record_results if result["correct_selection"]
    )
    successful_predictions = sum(
        1 for result in record_results if result["status"] == "predicted"
    )

    def rate(numerator: int, denominator: int) -> float:
        return numerator / denominator if denominator else 0.0

    return {
        "definitions": {
            "exact_product_match": (
                "selected prediction string exactly equals the golden record "
                "product_smiles string"
            ),
            "canonical_smiles_match": (
                "selected canonical SMILES equals the golden record "
                "canonical_product_smiles"
            ),
            "top_k_model_accuracy": (
                "any raw model candidate among ranks 1..k canonicalizes to "
                "the golden canonical product; computed before validation "
                "rejection/deduplication"
            ),
            "chemical_validity_rate": (
                "chemically_valid candidates / total generated candidates "
                "(candidate_validator chemical_valid=true)"
            ),
            "invalid_candidate_rate": (
                "candidates failing validation / total generated candidates"
            ),
            "duplicate_candidate_rate": (
                "valid candidates marked is_duplicate / total generated "
                "candidates"
            ),
            "correct_selection_rate": (
                "records where selected valid non-rejected candidate "
                "canonical SMILES matches expected canonical product / all "
                "golden records"
            ),
        },
        "total_records": total_records,
        "successful_predictions": successful_predictions,
        "failed_predictions": total_records - successful_predictions,
        "exact_product_match_count": exact_count,
        "exact_product_match_rate": rate(exact_count, total_records),
        "canonical_smiles_match_count": canonical_count,
        "canonical_smiles_match_rate": rate(canonical_count, total_records),
        "top_k": top_k,
        "top_1_accuracy": rate(top1_count, total_records),
        "top_3_accuracy": rate(top3_count, total_records),
        "top_5_accuracy": rate(top5_count, total_records),
        "top_k_accuracy": rate(topk_count, total_records),
        "total_candidates": total_candidates,
        "chemically_valid_candidates": chemical_valid,
        "invalid_candidates": invalid,
        "duplicate_candidates": duplicates,
        "reactant_duplicate_candidates": reactant_duplicates,
        "chemical_validity_rate": rate(chemical_valid, total_candidates),
        "invalid_candidate_rate": rate(invalid, total_candidates),
        "duplicate_candidate_rate": rate(duplicates, total_candidates),
        "correct_selection_count": correct_selection_count,
        "correct_selection_rate": rate(correct_selection_count, total_records),
        "correct_selection_rate_among_predictions": rate(
            sum(
                1
                for result in record_results
                if result["status"] == "predicted"
                and result["correct_selection"]
            ),
            successful_predictions,
        ),
        "chemical_validity_is_not_prediction_accuracy": True,
        "model_scores_are_calibrated_confidence": False,
        "model_scores_note": (
            "model_score values are raw ReactionT5v2 beam scores preserved "
            "for audit/ranking; they are not calibrated probabilities or "
            "confidence values, and prediction confidence remains null."
        ),
    }


def run_golden_evaluation(
    endpoint: str,
    *,
    timeout: float = 120.0,
    num_beams: int = 5,
    num_return_sequences: int = 5,
    top_k: int = 5,
    dataset_path: Path | str = DEFAULT_GOLDEN_DATASET,
) -> dict[str, Any]:
    normalized_endpoint = validate_endpoint(endpoint)
    dataset_file = Path(dataset_path)
    records = load_golden_dataset(dataset_file)
    dataset_bytes = dataset_file.read_bytes()
    dataset_sha256 = hashlib.sha256(dataset_bytes).hexdigest()

    raw_responses: list[dict[str, Any]] = []
    validation_results: list[dict[str, Any]] = []
    record_results: list[dict[str, Any]] = []

    for record in records:
        reaction_id = record.get("reaction_id")
        request = build_golden_request(record)
        prediction_run = _run_prediction_request(
            request,
            endpoint=normalized_endpoint,
            timeout=timeout,
            num_beams=num_beams,
            num_return_sequences=num_return_sequences,
        )
        result = prediction_run.get("result")
        metadata = prediction_run.get("metadata")
        error = prediction_run.get("error")
        prediction = result.get("prediction") if isinstance(result, dict) else None

        raw_responses.append(
            {
                "reaction_id": reaction_id,
                "request": request,
                "exchanges": prediction_run.get("exchanges", []),
                "error": error,
            }
        )
        validation_results.append(
            {
                "reaction_id": reaction_id,
                "prediction": prediction,
                "confidence": (
                    result.get("confidence") if isinstance(result, dict) else None
                ),
                "prediction_metadata": metadata,
                "candidate_validation": (
                    metadata.get("candidate_validation")
                    if isinstance(metadata, dict)
                    else None
                ),
                "candidates": (
                    metadata.get("candidates")
                    if isinstance(metadata, dict)
                    else []
                ),
                "error": error,
            }
        )
        record_results.append(
            evaluate_record_result(
                record,
                prediction=prediction,
                metadata=metadata,
                error=error,
                top_k=top_k,
            )
        )

    metrics = compute_golden_metrics(record_results, top_k=top_k)
    return {
        "generated_at": _utc_now(),
        "endpoint": sanitize_endpoint(normalized_endpoint),
        "endpoint_includes_credentials": False,
        "dataset_path": str(dataset_file),
        "dataset_sha256": dataset_sha256,
        "record_count": len(records),
        "num_beams": num_beams,
        "num_return_sequences": num_return_sequences,
        "metrics": metrics,
        "records": record_results,
        "raw_responses": raw_responses,
        "validation_results": validation_results,
    }


def _write_json(path: Path, payload: Any) -> None:
    path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False, default=str),
        encoding="utf-8",
    )


def _render_markdown_report(summary: dict[str, Any]) -> str:
    lines = [
        "# ReactionT5v2 Live & Golden Evaluation Run",
        "",
        f"Generated: {summary.get('generated_at')}",
        f"Mode: {summary.get('mode')}",
        f"Status: {summary.get('status')}",
        f"Endpoint: {summary.get('endpoint') or 'not provided'}",
        "",
    ]
    if summary.get("blocked_reason"):
        lines.extend(
            [
                "## Blocked",
                "",
                summary["blocked_reason"],
                "",
            ]
        )
    live = summary.get("live_checks")
    if isinstance(live, dict):
        lines.extend(["## Live checks", ""])
        for check in live.get("checks", []):
            state = "PASS" if check.get("passed") else "FAIL"
            lines.append(
                f"- {state} `{check.get('name')}`: {check.get('detail')}"
            )
        transport = summary.get("transport_checks")
        if isinstance(transport, dict):
            lines.append("")
            lines.append(
                "Transport error checks (loopback, not model quality): "
                f"{'PASS' if transport.get('passed') else 'FAIL'}"
            )
        lines.append("")
    golden = summary.get("golden_evaluation")
    if isinstance(golden, dict) and "metrics" in golden:
        metrics = golden["metrics"]
        lines.extend(
            [
                "## Golden dataset metrics",
                "",
                f"- Records: {metrics.get('total_records')}",
                f"- Exact product match rate: "
                f"{metrics.get('exact_product_match_rate')}",
                f"- Canonical SMILES match rate: "
                f"{metrics.get('canonical_smiles_match_rate')}",
                f"- Top-1 accuracy: {metrics.get('top_1_accuracy')}",
                f"- Top-3 accuracy: {metrics.get('top_3_accuracy')}",
                f"- Top-5 accuracy: {metrics.get('top_5_accuracy')}",
                f"- Top-{metrics.get('top_k')} accuracy: "
                f"{metrics.get('top_k_accuracy')}",
                f"- Chemical validity rate: "
                f"{metrics.get('chemical_validity_rate')}",
                f"- Invalid candidate rate: "
                f"{metrics.get('invalid_candidate_rate')}",
                f"- Duplicate candidate rate: "
                f"{metrics.get('duplicate_candidate_rate')}",
                f"- Correct selection rate: "
                f"{metrics.get('correct_selection_rate')}",
                "",
                metrics.get("model_scores_note", ""),
                "",
                "Chemical validity is reported separately from prediction "
                "accuracy.",
                "",
            ]
        )
    elif isinstance(golden, dict) and golden.get("status"):
        lines.extend(
            [
                "## Golden dataset evaluation",
                "",
                f"- Status: {golden.get('status')}",
                f"- Reason: {golden.get('reason', '-')}",
                "",
            ]
        )
    lines.extend(
        [
            "## Artifacts",
            "",
        ]
    )
    for name in summary.get("artifact_files", []):
        lines.append(f"- `{name}`")
    lines.append("")
    return "\n".join(lines)


def run_evaluation(
    *,
    endpoint: str | None,
    mode: str = "all",
    output_dir: Path | str = DEFAULT_OUTPUT_DIR,
    timeout: float = 120.0,
    num_beams: int = 5,
    num_return_sequences: int = 5,
    top_k: int = 5,
    dataset_path: Path | str = DEFAULT_GOLDEN_DATASET,
) -> dict[str, Any]:
    """Run live and/or golden evaluation and save JSON/Markdown artifacts."""
    if mode not in {"all", "live", "golden"}:
        raise ValueError("mode must be one of: all, live, golden")
    if top_k < 1:
        raise ValueError("top_k must be a positive integer")
    if timeout <= 0:
        raise ValueError("timeout must be positive")

    output_path = Path(output_dir)
    output_path.mkdir(parents=True, exist_ok=True)
    summary: dict[str, Any] = {
        "generated_at": _utc_now(),
        "mode": mode,
        "status": "blocked",
        "endpoint": sanitize_endpoint(endpoint) if endpoint else None,
        "endpoint_includes_credentials": False,
        "blocked_reason": None,
        "artifact_files": [],
    }

    if not endpoint:
        summary["blocked_reason"] = (
            "Live ReactionT5v2 testing is blocked: no endpoint was provided. "
            "Supply --endpoint http://<MODEL_HOST>:8000 or set "
            "REACTION_T5V2_ENDPOINT. No network requests were made."
        )
        artifact_files = _save_summary(output_path, summary)
        summary["artifact_files"] = artifact_files
        return summary

    try:
        normalized_endpoint = validate_endpoint(endpoint)
    except ValueError as error:
        summary["blocked_reason"] = str(error)
        summary["status"] = "blocked"
        artifact_files = _save_summary(output_path, summary)
        summary["artifact_files"] = artifact_files
        return summary

    summary["endpoint"] = sanitize_endpoint(normalized_endpoint)
    artifact_files: list[str] = []

    live: dict[str, Any] | None = None
    transport: dict[str, Any] | None = None
    if mode in {"all", "live"}:
        live = run_live_checks(
            normalized_endpoint,
            timeout=timeout,
            num_beams=num_beams,
            num_return_sequences=num_return_sequences,
        )
        transport = run_transport_checks(timeout=timeout)
        _write_json(
            output_path / "live_health.json",
            {
                "generated_at": summary["generated_at"],
                "endpoint": summary["endpoint"],
                **live["health"],
            },
        )
        _write_json(
            output_path / "live_predict_forward_raw.json",
            {
                "generated_at": summary["generated_at"],
                "endpoint": summary["endpoint"],
                "request": live["representative_request"],
                "raw_predictions": live["raw_predictions"],
                "exchanges": (
                    live["prediction_run"].get("exchanges", [])
                    if isinstance(live["prediction_run"], dict)
                    else []
                ),
                "error": (
                    live["prediction_run"].get("error")
                    if isinstance(live["prediction_run"], dict)
                    else None
                ),
            },
        )
        _write_json(
            output_path / "live_predict_forward_validation.json",
            {
                "generated_at": summary["generated_at"],
                "endpoint": summary["endpoint"],
                "validation_evaluation": live["validation_evaluation"],
                "prediction_metadata": (
                    live["prediction_run"].get("metadata")
                    if isinstance(live["prediction_run"], dict)
                    else None
                ),
            },
        )
        _write_json(
            output_path / "live_transport_checks.json",
            {
                "generated_at": summary["generated_at"],
                **transport,
            },
        )
        artifact_files.extend(
            [
                "live_health.json",
                "live_predict_forward_raw.json",
                "live_predict_forward_validation.json",
                "live_transport_checks.json",
            ]
        )
        summary["live_checks"] = live
        summary["transport_checks"] = transport

    golden: dict[str, Any] | None = None
    should_run_golden = mode in {"all", "golden"} and (
        mode == "golden"
        or (
            live is not None
            and live.get("endpoint_reachable")
            and live["health"]["healthy"]
        )
    )
    if mode in {"all", "golden"} and not should_run_golden:
        golden = {
            "status": "skipped",
            "reason": (
                "Endpoint was not reachable at /health; golden dataset "
                "evaluation was not attempted."
            ),
        }
        summary["golden_evaluation"] = golden
    elif should_run_golden:
        golden = run_golden_evaluation(
            normalized_endpoint,
            timeout=timeout,
            num_beams=num_beams,
            num_return_sequences=num_return_sequences,
            top_k=top_k,
            dataset_path=dataset_path,
        )
        _write_json(
            output_path / "golden_raw_responses.json",
            {
                "generated_at": golden["generated_at"],
                "endpoint": golden["endpoint"],
                "dataset_path": golden["dataset_path"],
                "dataset_sha256": golden["dataset_sha256"],
                "records": golden["raw_responses"],
            },
        )
        _write_json(
            output_path / "golden_validation_results.json",
            {
                "generated_at": golden["generated_at"],
                "endpoint": golden["endpoint"],
                "records": golden["validation_results"],
            },
        )
        _write_json(
            output_path / "golden_evaluation.json",
            {
                key: value
                for key, value in golden.items()
                if key not in {"raw_responses", "validation_results"}
            },
        )
        artifact_files.extend(
            [
                "golden_raw_responses.json",
                "golden_validation_results.json",
                "golden_evaluation.json",
            ]
        )
        summary["golden_evaluation"] = {
            "status": "completed",
            "generated_at": golden["generated_at"],
            "endpoint": golden["endpoint"],
            "dataset_path": golden["dataset_path"],
            "dataset_sha256": golden["dataset_sha256"],
            "record_count": golden["record_count"],
            "num_beams": golden["num_beams"],
            "num_return_sequences": golden["num_return_sequences"],
            "metrics": golden["metrics"],
            "records": golden["records"],
        }

    live_passed = bool(
        live is not None
        and live.get("passed")
        and transport is not None
        and transport.get("passed")
    )
    summary_checks_ok = True
    if mode in {"all", "live"}:
        summary_checks_ok = live_passed
    if isinstance(golden, dict) and golden.get("status") == "skipped":
        summary_checks_ok = False
    summary["status"] = (
        "completed" if summary_checks_ok else "completed_with_failures"
    )
    summary["artifact_files"] = artifact_files
    artifact_files = _save_summary(output_path, summary)
    summary["artifact_files"] = artifact_files
    return summary


def _save_summary(output_path: Path, summary: dict[str, Any]) -> list[str]:
    artifact_files = list(summary.get("artifact_files") or [])
    summary_path = output_path / "run_summary.json"
    report_path = output_path / "run_report.md"
    _write_json(summary_path, summary)
    report_path.write_text(_render_markdown_report(summary), encoding="utf-8")
    for name in ("run_summary.json", "run_report.md"):
        if name not in artifact_files:
            artifact_files.append(name)
    summary["artifact_files"] = artifact_files
    # Rewrite with the complete artifact list included.
    _write_json(summary_path, summary)
    report_path.write_text(_render_markdown_report(summary), encoding="utf-8")
    return artifact_files
