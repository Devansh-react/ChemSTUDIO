"""HTTP-level integration tests for the deployed-model client."""

from __future__ import annotations

import json
import socket
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any, Callable

import pytest

import api.routes as routes
from database.database import Database


class _StubLLMResponse:
    content = "0.9"


def _mock_auxiliary_llms(
    monkeypatch: pytest.MonkeyPatch, test_database_url: str
) -> None:
    monkeypatch.setattr(
        routes, "Database", lambda: Database(test_database_url)
    )
    monkeypatch.setenv("ENABLE_LLM_PREDICTION_FALLBACK", "0")
    monkeypatch.setattr(
        "tools.verification.Context_verifier.call_llm",
        lambda prompt: _StubLLMResponse(),
    )
    monkeypatch.setattr(
        "tools.verification.mechaism_verifier.call_llm",
        lambda prompt: _StubLLMResponse(),
    )
    monkeypatch.setattr(
        "agents.explainer.call_llm",
        lambda prompt: SimpleNamespace(content="Mock explanation report."),
    )


@contextmanager
def _model_server(
    predict_handler: Callable[[dict[str, Any]], tuple[int, Any]],
    health_status: int = 200,
):
    calls: dict[str, Any] = {"predict": [], "health": 0}

    class Handler(BaseHTTPRequestHandler):
        def _write(self, status_code: int, payload: Any) -> None:
            data = (
                payload
                if isinstance(payload, bytes)
                else json.dumps(payload).encode("utf-8")
            )
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            if self.path == "/health":
                calls["health"] += 1
                self._write(health_status, {"status": "stub"})
                return
            self._write(404, {"error": "not found"})

        def do_POST(self) -> None:
            if self.path != "/predict":
                self._write(404, {"error": "not found"})
                return
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length) or b"{}")
            calls["predict"].append(payload)
            status_code, body = predict_handler(payload)
            self._write(status_code, body)

        def log_message(self, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", calls
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _closed_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_predict_reports_model_connection_failure(
    api_client, registered_user, test_database_url, monkeypatch
):
    _mock_auxiliary_llms(monkeypatch, test_database_url)
    monkeypatch.setenv(
        "MODEL_ENDPOINT", f"http://127.0.0.1:{_closed_port()}"
    )
    monkeypatch.setenv("MODEL_TIMEOUT", "2")

    response = api_client.post(
        "/predict",
        headers=registered_user["headers"],
        json={"reactants": "CCO", "mechanism": "Oxidation"},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is False
    assert body["prediction"] is None
    assert body["confidence"] is None
    assert any(
        "Prediction service unavailable" in warning
        for warning in body["warnings"]
    ), body["warnings"]


@pytest.mark.parametrize(
    ("status_code", "payload"),
    [
        (200, b"not-valid-json"),
        (200, {"success": True}),
        (200, {"success": False, "error": "model exploded"}),
        (502, {"detail": "upstream"}),
    ],
)
def test_predict_rejects_invalid_model_responses(
    api_client,
    registered_user,
    test_database_url,
    monkeypatch,
    status_code,
    payload,
):
    _mock_auxiliary_llms(monkeypatch, test_database_url)
    with _model_server(lambda request: (status_code, payload)) as (
        model_url,
        _,
    ):
        monkeypatch.setenv("MODEL_ENDPOINT", model_url)
        response = api_client.post(
            "/predict",
            headers=registered_user["headers"],
            json={"reactants": "CCO", "mechanism": "Oxidation"},
        )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is False
    assert body["prediction"] is None
    assert "Prediction service unavailable." in body["warnings"]
    warnings = " ".join(body["warnings"])
    assert "model exploded" not in warnings
    assert "invalid JSON" not in warnings
    assert "Prediction API" not in warnings


@pytest.mark.parametrize("confidence", [0.87, None])
def test_predict_preserves_model_confidence_from_real_http_response(
    api_client,
    registered_user,
    test_database_url,
    monkeypatch,
    confidence,
):
    _mock_auxiliary_llms(monkeypatch, test_database_url)
    payload: dict[str, Any] = {"success": True, "prediction": "CC=O"}
    if confidence is not None:
        payload["confidence"] = confidence

    with _model_server(lambda request: (200, payload)) as (model_url, _):
        monkeypatch.setenv("MODEL_ENDPOINT", model_url)
        response = api_client.post(
            "/predict",
            headers=registered_user["headers"],
            json={"reactants": "CCO", "mechanism": "Oxidation"},
        )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is True, body["warnings"]
    assert body["prediction"] == "CC=O"
    if confidence is None:
        assert body["confidence"] is None
    else:
        assert body["confidence"] == pytest.approx(confidence)


def test_health_uses_model_health_route_without_running_inference(
    api_client, test_database_url, monkeypatch
):
    _mock_auxiliary_llms(monkeypatch, test_database_url)
    with _model_server(
        lambda request: (200, {"success": True, "prediction": "CC=O"}),
        health_status=200,
    ) as (model_url, calls):
        monkeypatch.setenv("MODEL_ENDPOINT", model_url)
        response = api_client.get("/health")

    assert response.status_code == 200, response.text
    assert response.json()["model"]["available"] is True
    assert calls["health"] >= 1
    assert calls["predict"] == []


def test_health_returns_503_when_model_health_route_fails(
    api_client, test_database_url, monkeypatch
):
    _mock_auxiliary_llms(monkeypatch, test_database_url)
    with _model_server(
        lambda request: (200, {"success": True, "prediction": "CC=O"}),
        health_status=503,
    ) as (model_url, calls):
        monkeypatch.setenv("MODEL_ENDPOINT", model_url)
        response = api_client.get("/health")

    assert response.status_code == 503
    assert response.json()["model"]["available"] is False
    assert calls["predict"] == []


def test_prediction_service_failure_is_distinct_from_invalid_chemistry(
    api_client, registered_user, test_database_url, monkeypatch
):
    _mock_auxiliary_llms(monkeypatch, test_database_url)
    monkeypatch.setenv(
        "MODEL_ENDPOINT", f"http://127.0.0.1:{_closed_port()}"
    )
    failure = api_client.post(
        "/predict",
        headers=registered_user["headers"],
        json={"reactants": "CCO", "mechanism": "Oxidation"},
    ).json()

    with _model_server(
        lambda request: (
            200,
            {
                "success": True,
                "prediction": "not a smiles",
                "confidence": 0.9,
            },
        )
    ) as (model_url, _):
        monkeypatch.setenv("MODEL_ENDPOINT", model_url)
        invalid = api_client.post(
            "/predict",
            headers=registered_user["headers"],
            json={"reactants": "CCO", "mechanism": "Oxidation"},
        ).json()

    assert failure["prediction"] is None
    assert not failure["verification"]["results"]
    assert any(
        "Prediction service unavailable" in warning
        for warning in failure["warnings"]
    )

    assert invalid["prediction"] == "not a smiles"
    assert invalid["verification"]["results"]["product_validation"] is False
    assert any(
        "Product validation failed" in warning
        for warning in invalid["warnings"]
    )
