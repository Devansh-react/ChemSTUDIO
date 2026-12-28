"""Opt-in live integration tests for a running ReactionT5v2 service.

These tests exercise the configured HTTP service at ``REACTION_T5V2_ENDPOINT``
and are skipped unless ``REACTION_T5V2_LIVE_TEST`` is explicitly enabled
(``1``/``true``/``yes``/``on``) and an endpoint is configured. They are kept
separate from PR unit/integration jobs and require an operator-provided model
service; CI must not assume an always-running model dependency.

Run locally against a real service:

    REACTION_T5V2_LIVE_TEST=1 \
    REACTION_T5V2_ENDPOINT=https://t5v2.example \
    python -m pytest -q tests/live/test_reaction_t5v2_live.py
"""

from __future__ import annotations

import math
import os
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
import requests

from tools.prediction.reaction_t5v2_adapter import (
    PredictionAPIError,
    PredictionConnectionError,
    PredictionTimeoutError,
    ReactionT5v2Adapter,
)

LIVE_TEST_FLAG = os.getenv("REACTION_T5V2_LIVE_TEST", "").strip().lower()
LIVE_ENDPOINT = os.getenv("REACTION_T5V2_ENDPOINT", "").strip().rstrip("/")
LIVE_ENABLED = LIVE_TEST_FLAG in {"1", "true", "yes", "on"}

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        not LIVE_ENABLED,
        reason=(
            "Opt-in live ReactionT5v2 tests require "
            "REACTION_T5V2_LIVE_TEST=1."
        ),
    ),
    pytest.mark.skipif(
        not LIVE_ENDPOINT,
        reason=(
            "Opt-in live ReactionT5v2 tests require REACTION_T5V2_ENDPOINT."
        ),
    ),
]


def _live_timeout() -> float:
    raw = (
        os.getenv("REACTION_T5V2_LIVE_TIMEOUT")
        or os.getenv("REACTION_T5V2_TIMEOUT")
        or "120"
    )
    try:
        timeout = float(raw)
    except (TypeError, ValueError):
        pytest.fail(
            "REACTION_T5V2_LIVE_TIMEOUT/REACTION_T5V2_TIMEOUT must be a "
            "positive number."
        )
    if not math.isfinite(timeout) or timeout <= 0:
        pytest.fail(
            "REACTION_T5V2_LIVE_TIMEOUT/REACTION_T5V2_TIMEOUT must be a "
            "positive number."
        )
    return timeout


class _RecordingSession(requests.Session):
    """Real requests session that captures the exact live HTTP exchange."""

    def __init__(self) -> None:
        super().__init__()
        self.last_request: dict | None = None
        self.last_response: dict | None = None

    def post(self, url, **kwargs):
        response = super().post(url, **kwargs)
        try:
            raw_json = response.json()
        except ValueError:
            raw_json = None
        self.last_request = {
            "url": url,
            "json": kwargs.get("json"),
            "timeout": kwargs.get("timeout"),
        }
        self.last_response = {
            "status_code": response.status_code,
            "json": raw_json,
        }
        return response


@pytest.fixture(scope="module")
def live_adapter():
    adapter = ReactionT5v2Adapter(
        endpoint=LIVE_ENDPOINT,
        timeout=_live_timeout(),
        num_beams=5,
        num_return_sequences=5,
        session=_RecordingSession(),
    )
    try:
        yield adapter
    finally:
        adapter.close()


@pytest.fixture(scope="module")
def live_prediction(live_adapter):
    payload = live_adapter.build_payload("CCO", reagent="PCC")
    try:
        result = live_adapter.predict_or_raise(
            "CCO",
            reagent="PCC",
            num_beams=5,
            num_return_sequences=5,
        )
    except PredictionAPIError as exc:
        pytest.fail(
            "Live ReactionT5v2 prediction failed "
            f"({exc.error_type}): {exc.message}"
        )

    request = live_adapter.session.last_request
    response = live_adapter.session.last_response
    assert request is not None and response is not None
    return SimpleNamespace(
        payload=payload,
        result=result,
        request=request,
        response=response,
    )


def test_live_reaction_t5v2_health_endpoint(live_adapter):
    assert live_adapter.health_url == f"{LIVE_ENDPOINT}/health"
    assert (
        live_adapter.check_health(timeout=min(_live_timeout(), 30.0))
        is True
    )


def test_live_predict_forward_request_contract(live_prediction):
    request = live_prediction.request
    response = live_prediction.response
    result = live_prediction.result

    assert request["url"] == f"{LIVE_ENDPOINT}/predict/forward"
    assert response["status_code"] == 200
    assert request["json"] == live_prediction.payload
    assert set(request["json"]) == {
        "reactant",
        "reagent",
        "num_beams",
        "num_return_sequences",
    }
    assert request["json"]["reactant"] == "CCO"
    assert request["json"]["reagent"] == "PCC"
    assert request["json"]["num_beams"] == 5
    assert request["json"]["num_return_sequences"] == 5
    assert result["success"] is True
    assert result["metadata"]["candidate_count"] == len(
        result["candidates"]
    )


def test_live_predict_forward_returns_multiple_candidates_preserving_ranks_and_scores(
    live_prediction,
):
    raw_predictions = (live_prediction.response["json"] or {}).get(
        "predictions"
    )
    assert isinstance(raw_predictions, list)
    assert len(raw_predictions) >= 2, (
        "Expected multiple candidates from live ReactionT5v2 with "
        "num_return_sequences=5."
    )

    candidates = live_prediction.result["candidates"]
    expected = [
        {
            "model_rank": prediction["rank"],
            "smiles": prediction["smiles"],
            "model_score": prediction["score"],
        }
        for prediction in raw_predictions
    ]
    assert candidates == expected

    ranks = [candidate["model_rank"] for candidate in candidates]
    assert all(
        isinstance(rank, int) and not isinstance(rank, bool) and rank >= 1
        for rank in ranks
    )
    assert len(ranks) == len(set(ranks))
    for candidate in candidates:
        score = candidate["model_score"]
        assert (
            isinstance(score, (int, float))
            and not isinstance(score, bool)
            and math.isfinite(float(score))
        )


def test_live_predict_forward_returns_parseable_smiles(live_prediction):
    from rdkit import Chem

    candidates = live_prediction.result["candidates"]
    assert candidates
    invalid = [
        candidate.get("smiles")
        for candidate in candidates
        if not isinstance(candidate.get("smiles"), str)
        or not candidate["smiles"].strip()
        or Chem.MolFromSmiles(candidate["smiles"]) is None
    ]
    assert invalid == []


class _SilentRequestHandler(BaseHTTPRequestHandler):
    """Real HTTP handler that stalls past the adapter timeout."""

    def do_POST(self):
        try:
            content_length = int(self.headers.get("Content-Length", "0"))
            if content_length > 0:
                self.rfile.read(content_length)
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

    def log_message(self, format, *args):
        return


class _SilentServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def test_live_timeout_failure_is_reported_as_structured_timeout():
    server = _SilentServer(("127.0.0.1", 0), _SilentRequestHandler)
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.05},
        daemon=True,
    )
    thread.start()
    adapter = ReactionT5v2Adapter(
        endpoint=f"http://127.0.0.1:{server.server_address[1]}",
        timeout=0.2,
        session=requests.Session(),
        health_session=requests.Session(),
    )
    result = None
    try:
        with pytest.raises(PredictionTimeoutError):
            adapter.predict_or_raise("CCO")
        result = adapter.predict_forward("CCO")
    finally:
        adapter.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    assert result is not None
    assert result["success"] is False
    assert result["error"]["type"] == "timeout"
    assert result["candidates"] == []
    assert result["metadata"] == {"candidate_count": 0}


def test_live_connection_failure_is_reported_as_structured_connection_error():
    # Deterministic real connection failure that behaves the same on Linux and
    # Windows: accept the TCP connection and close it without an HTTP response.
    # An unconnected loopback port can surface as ConnectTimeout on Windows.
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(8)
    listener.settimeout(0.2)
    port = int(listener.getsockname()[1])
    stop = threading.Event()

    def close_incoming_connections():
        while not stop.is_set():
            try:
                connection, _ = listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            else:
                connection.close()

    thread = threading.Thread(
        target=close_incoming_connections, daemon=True
    )
    thread.start()
    adapter = ReactionT5v2Adapter(
        endpoint=f"http://127.0.0.1:{port}",
        timeout=2.0,
        session=requests.Session(),
        health_session=requests.Session(),
    )
    result = None
    try:
        with pytest.raises(PredictionConnectionError):
            adapter.predict_or_raise("CCO")
        result = adapter.predict_forward("CCO")
    finally:
        adapter.close()
        stop.set()
        listener.close()
        thread.join(timeout=2)

    assert result is not None
    assert result["success"] is False
    assert result["error"]["type"] == "connection_error"
    assert result["candidates"] == []
    assert result["metadata"] == {"candidate_count": 0}
