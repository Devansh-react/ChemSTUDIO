"""Unit tests for extracting and validating LLM fallback products."""

from __future__ import annotations

import os

import httpx
import pytest

import utils.llm as llm
from agents.predictor import _extract_product_smiles, predict_reaction
from graph.state import create_prediction_state
from tools.prediction.Rxn_predict_tool import PredictionAPIError
from utils.llm import LLMUnavailableError


def test_extracts_smiles_from_prose():
    product = _extract_product_smiles(
        "The product is acetaldehyde (CC=O).",
        "CCO",
        {"reagent": "PCC"},
        "Oxidation",
        None,
    )

    assert product == "CC=O"


def test_extracts_smiles_from_code_block():
    product = _extract_product_smiles(
        "```smiles\nCC=O\n```",
        "CCO",
        {"reagent": "PCC"},
        "Oxidation",
        None,
    )

    assert product == "CC=O"


def test_rejects_echoed_substrate():
    product = _extract_product_smiles(
        "CCO", "CCO", {}, "Oxidation", None
    )

    assert product is None


def test_rejects_product_that_exceeds_carbon_budget():
    product = _extract_product_smiles(
        "COc1ccc(O)cc1", "CCO", {}, "Oxidation", None
    )

    assert product is None


def test_rejects_invalid_smiles():
    product = _extract_product_smiles(
        "not a smiles", "CCO", {}, "Oxidation", None
    )

    assert product is None


class _FailingProvider:
    def __init__(self, error: Exception):
        self.error = error

    def invoke(self, prompt):
        raise self.error


class _WorkingProvider:
    def invoke(self, prompt):
        return f"response:{prompt}"


def test_call_llm_falls_back_on_connection_error(monkeypatch):
    monkeypatch.setattr(
        llm,
        "get_nemotron_model",
        lambda: _FailingProvider(
            httpx.ConnectError("connection refused")
        ),
    )
    monkeypatch.setattr(
        llm, "get_mistral_model", lambda: _WorkingProvider()
    )

    assert llm.call_llm("prompt") == "response:prompt"


def test_call_llm_returns_sanitized_structured_failure(monkeypatch):
    class ProviderDenied(Exception):
        status_code = 402

    def fail(provider):
        def factory():
            raise ProviderDenied(
                f"{provider} secret-token provider-response-body"
            )

        return factory

    monkeypatch.setattr(llm, "get_nemotron_model", fail("nemotron"))
    monkeypatch.setattr(llm, "get_mistral_model", fail("mistral"))

    with pytest.raises(LLMUnavailableError) as error:
        llm.call_llm("prompt")

    failures = error.value.failures
    assert [failure["provider"] for failure in failures] == [
        "nemotron",
        "mistral",
    ]
    assert all(
        failure["error_type"] == "ProviderDenied" for failure in failures
    )
    assert all(failure["status_code"] == 402 for failure in failures)
    assert "secret-token" not in str(error.value)
    assert "secret-token" not in repr(failures)


def test_provider_keys_are_trimmed(monkeypatch):
    monkeypatch.setenv("NEMOTRON_API_KEY", "  test-nemotron-key  ")

    model = llm.get_nemotron_model()

    assert os.environ["NEMOTRON_API_KEY"] == "test-nemotron-key"
    assert model.openai_api_key() == "test-nemotron-key"


def test_blank_provider_key_is_rejected(monkeypatch):
    monkeypatch.setenv("MISTRAL_API_KEY", "   ")

    with pytest.raises(ValueError):
        llm.get_mistral_model()


def test_llm_timeout_and_retries_are_bounded(monkeypatch):
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    monkeypatch.setenv("LLM_TIMEOUT_SECONDS", "5")
    monkeypatch.setenv("LLM_MAX_RETRIES", "0")

    model = llm.get_mistral_model()

    assert model.request_timeout == 5
    assert model.max_retries == 0


class _FailingPredictor:
    def __init__(self, request):
        self.request = request

    def predict(self):
        raise PredictionAPIError("secret-token provider=internal-detail")

    def close(self):
        pass


class _InvalidProductPredictor:
    def __init__(self, request):
        self.request = request

    def predict(self):
        from tools.prediction.Rxn_predict_tool import PredictionAPIError

        raise PredictionAPIError(
            "No chemically valid candidate was returned by the model."
        )

    def close(self):
        pass


def test_remote_model_failure_is_sanitized(monkeypatch):
    monkeypatch.setattr(
        "agents.predictor.ReactionPredictor", _FailingPredictor
    )
    state = create_prediction_state("CCO", {}, "Oxidation")
    state["canonical_smiles"] = "CCO"

    result = predict_reaction(state)

    assert result["status"] == "failed"
    assert result["warnings"][-1] == "Prediction service unavailable."
    assert result["prediction_failure"] == {
        "stage": "remote_model",
        "error_type": "PredictionAPIError",
    }
    assert "secret-token" not in repr(result)


def test_llm_fallback_failure_is_reported_internally(monkeypatch):
    monkeypatch.setenv("ENABLE_LLM_PREDICTION_FALLBACK", "1")
    monkeypatch.setattr(
        "agents.predictor.ReactionPredictor", _InvalidProductPredictor
    )

    llm_called = []

    def unavailable(prompt):
        llm_called.append(prompt)
        raise LLMUnavailableError(
            [
                {
                    "provider": "nemotron",
                    "error_type": "APIConnectionError",
                    "status_code": None,
                },
                {
                    "provider": "mistral",
                    "error_type": "ProviderDenied",
                    "status_code": 402,
                },
            ]
        )

    monkeypatch.setattr("agents.predictor.call_llm", unavailable)
    state = create_prediction_state("CCO", {}, "Oxidation")
    state["canonical_smiles"] = "CCO"

    result = predict_reaction(state)

    assert result["prediction"] is None
    assert result["status"] == "failed"
    # LLM fallback must not be triggered by candidate validation failure
    assert llm_called == []
    failure = result["prediction_failure"]
    assert failure["stage"] == "remote_model"
    assert failure["error_type"] == "PredictionAPIError"
    assert "APIConnectionError" not in " ".join(result["warnings"])
