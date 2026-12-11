"""Startup wiring tests for configuration validation."""

from __future__ import annotations

from fastapi.testclient import TestClient


def test_api_startup_runs_provider_key_validation(monkeypatch):
    import api.main as main

    calls: list[bool] = []
    monkeypatch.setattr(
        main, "ensure_provider_keys", lambda: calls.append(True)
    )

    with TestClient(main.app):
        pass

    assert calls == [True]
