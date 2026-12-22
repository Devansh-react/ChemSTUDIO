"""Phase 1 configuration, predictor-boundary, and health-check tests."""

from __future__ import annotations

import asyncio
from unittest.mock import Mock

import pytest

import api.main as main
from Config.settings import Settings
from tools.prediction.Rxn_predict_tool import (
    PredictionAPIError,
    ReactionPredictor,
    resolve_legacy_model_endpoint,
)
from tools.prediction.reaction_t5v2_adapter import (
    resolve_reaction_t5v2_endpoint,
)

ENDPOINT = "https://t5v2.example"


@pytest.fixture(autouse=True)
def _clean_prediction_env(monkeypatch: pytest.MonkeyPatch):
    for name in (
        "REACTION_T5V2_ENDPOINT",
        "REACTION_T5V2_TIMEOUT",
        "REACTION_T5V2_NUM_BEAMS",
        "REACTION_T5V2_NUM_RETURN_SEQUENCES",
        "MODEL_ENDPOINT",
    ):
        monkeypatch.delenv(name, raising=False)


def _mock_response(payload):
    response = Mock()
    response.status_code = 200
    response.ok = True
    response.raise_for_status.return_value = None
    response.json.return_value = payload
    return response


def test_settings_expose_explicit_reaction_t5v2_defaults_without_modal():
    settings = Settings(_env_file=None)

    assert settings.reaction_t5v2_endpoint == ""
    assert settings.reaction_t5v2_timeout == 60.0
    assert settings.reaction_t5v2_num_beams == 5
    assert settings.reaction_t5v2_num_return_sequences == 5
    # Compatibility attribute no longer exposes a Modal URL.
    assert settings.model_endpoint == ""


def test_settings_read_reaction_t5v2_environment_overrides(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("REACTION_T5V2_ENDPOINT", "https://t5v2.example")
    monkeypatch.setenv("REACTION_T5V2_TIMEOUT", "12.5")
    monkeypatch.setenv("REACTION_T5V2_NUM_BEAMS", "7")
    monkeypatch.setenv("REACTION_T5V2_NUM_RETURN_SEQUENCES", "9")
    monkeypatch.setenv("MODEL_ENDPOINT", "https://old.modal.run")

    settings = Settings(_env_file=None)

    assert settings.reaction_t5v2_endpoint == "https://t5v2.example"
    assert settings.reaction_t5v2_timeout == 12.5
    assert settings.reaction_t5v2_num_beams == 7
    assert settings.reaction_t5v2_num_return_sequences == 9
    assert settings.model_endpoint == ""


def test_legacy_modal_endpoint_is_never_used_as_a_fallback(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv(
        "MODEL_ENDPOINT", "https://chemstudio--predict.modal.run"
    )

    assert resolve_reaction_t5v2_endpoint() == ""
    assert resolve_legacy_model_endpoint() == ""

    with pytest.raises(ValueError, match="MODEL_ENDPOINT"):
        ReactionPredictor({"canonical_smiles": "CCO"})


def test_explicit_non_modal_legacy_endpoint_remains_supported(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("MODEL_ENDPOINT", "http://127.0.0.1:9999/")

    assert resolve_legacy_model_endpoint() == "http://127.0.0.1:9999"

    predictor = ReactionPredictor({"canonical_smiles": "CCO"})
    try:
        assert predictor.mode == "legacy"
        assert predictor.predict_endpoint == (
            "http://127.0.0.1:9999/predict"
        )
        assert predictor.health_url == "http://127.0.0.1:9999/health"
    finally:
        predictor.close()


def test_reaction_predictor_routes_t5v2_requests_and_preserves_candidates(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("REACTION_T5V2_ENDPOINT", ENDPOINT)
    monkeypatch.setenv("REACTION_T5V2_NUM_BEAMS", "4")
    monkeypatch.setenv("REACTION_T5V2_NUM_RETURN_SEQUENCES", "3")
    predictor = ReactionPredictor(
        {
            "canonical_smiles": "N#[C-].CCBr.[Na+]",
            "original_smiles": "CCBr.[Na+].[C-]#N",
            "conditions": {
                "solvent": "DMF",
                "temperature": "25 C",
            },
            "retrieved_context": [
                {"content": "SECRET RAG TEXT", "source": "paper.pdf"}
            ],
        }
    )
    mock_session = Mock()
    mock_session.post.return_value = _mock_response(
        {
            "task": "forward",
            "input": "CCBr.[Na+].[C-]#N",
            "model": "ReactionT5v2-base",
            "predictions": [
                {"rank": 2, "smiles": "CC=O", "score": -2.3},
                {"rank": 1, "smiles": "N#CCC", "score": -0.4},
            ],
        }
    )
    predictor.session = mock_session

    try:
        assert predictor.mode == "t5v2"
        payload = predictor.build_model_input()
        assert payload == {
            "reactant": "CCBr.[Na+].[C-]#N",
            "reagent": "solvent: DMF; temperature: 25 C",
            "num_beams": 4,
            "num_return_sequences": 3,
        }

        result = predictor.predict()

        assert result["success"] is True
        assert result["prediction"] == "N#CCC"
        assert result["confidence"] is None
        assert result["mechanism"] is None
        # Candidates are now enhanced with validation results.
        assert len(result["candidates"]) == 2
        assert result["candidates"][0]["model_rank"] == 2
        assert result["candidates"][0]["smiles"] == "CC=O"
        assert result["candidates"][0]["model_score"] == -2.3
        assert result["candidates"][0]["chemical_valid"] is True
        assert result["candidates"][1]["model_rank"] == 1
        assert result["candidates"][1]["smiles"] == "N#CCC"
        assert result["candidates"][1]["model_score"] == -0.4
        assert result["candidates"][1]["chemical_valid"] is True
        metadata = result["prediction_metadata"]
        assert metadata["model"] == "ReactionT5v2-base"
        assert metadata["task"] == "forward"
        assert metadata["candidate_count"] == 2
        assert metadata["candidates"] == result["candidates"]
        assert metadata["selected_model_rank"] == 1
        assert metadata["selected_model_score"] == -0.4
        assert metadata["model_reactants"] == "CCBr.[Na+].[C-]#N"
        assert metadata["candidates_validated"] == 2
        assert metadata["candidates_invalid"] == 0
        assert metadata["candidates_duplicate"] == 0

        call = mock_session.post.call_args
        assert call.args[0] == f"{ENDPOINT}/predict/forward"
        assert call.kwargs["json"] == payload
        assert "SECRET" not in str(call)
    finally:
        predictor.close()


def test_reaction_predictor_surfaces_malformed_t5v2_response(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("REACTION_T5V2_ENDPOINT", ENDPOINT)
    predictor = ReactionPredictor({"canonical_smiles": "CCO"})
    mock_session = Mock()
    mock_session.post.return_value = _mock_response({"predictions": []})
    predictor.session = mock_session

    try:
        with pytest.raises(PredictionAPIError, match="no predictions"):
            predictor.predict()
    finally:
        predictor.close()


def test_reaction_predictor_health_routes_to_t5v2_health_route(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("REACTION_T5V2_ENDPOINT", ENDPOINT)
    predictor = ReactionPredictor({"canonical_smiles": "CCO"})
    fake_health_session = Mock()
    fake_health_session.get.return_value = _mock_response({"status": "ok"})
    predictor.health_session = fake_health_session
    fake_session = Mock()
    predictor.session = fake_session

    try:
        assert predictor.check_health(timeout=2) is True
        fake_health_session.get.assert_called_once_with(
            f"{ENDPOINT}/health", timeout=2
        )
        assert fake_session.post.call_count == 0
    finally:
        predictor.close()


def test_model_health_reports_unconfigured_without_network(
    monkeypatch: pytest.MonkeyPatch,
):
    def fail_construct(request):
        raise AssertionError("must not construct predictor when unconfigured")

    monkeypatch.setattr(main, "ReactionPredictor", fail_construct)

    assert main._model_health() == {
        "configured": False,
        "available": False,
        "detail": "Prediction model endpoint is not configured.",
    }


def test_model_health_checks_reaction_t5v2_without_running_inference(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("REACTION_T5V2_ENDPOINT", ENDPOINT)
    calls: list[tuple] = []

    class _FakePredictor:
        def __init__(self, request):
            calls.append(("init", request))

        def check_health(self, timeout=10):
            calls.append(("health", timeout))
            return True

        def predict(self):
            raise AssertionError("health checks must not run prediction")

        def close(self):
            calls.append(("close",))

    monkeypatch.setattr(main, "ReactionPredictor", _FakePredictor)

    assert main._model_health() == {
        "configured": True,
        "available": True,
        "detail": None,
    }
    assert ("health", 2) in calls
    assert ("close",) in calls
    assert all(kind != "predict" for kind, *_ in calls)


@pytest.mark.parametrize("healthy", [False])
def test_model_health_reports_failed_health_check(
    monkeypatch: pytest.MonkeyPatch, healthy
):
    monkeypatch.setenv("REACTION_T5V2_ENDPOINT", ENDPOINT)

    class _UnhealthyPredictor:
        def __init__(self, request):
            pass

        def check_health(self, timeout=2):
            return healthy

        def close(self):
            pass

    monkeypatch.setattr(main, "ReactionPredictor", _UnhealthyPredictor)

    assert main._model_health() == {
        "configured": True,
        "available": False,
        "detail": "Prediction model health check failed.",
    }


def test_model_health_reports_constructor_failure_as_unavailable(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("REACTION_T5V2_ENDPOINT", ENDPOINT)

    class _BrokenPredictor:
        def __init__(self, request):
            raise RuntimeError("invalid configuration")

    monkeypatch.setattr(main, "ReactionPredictor", _BrokenPredictor)

    assert main._model_health() == {
        "configured": True,
        "available": False,
        "detail": "Prediction model health check failed.",
    }


def test_liveness_probe_does_not_touch_model_or_database(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(
        main,
        "_model_health",
        lambda: (_ for _ in ()).throw(
            AssertionError("liveness must not check the model")
        ),
    )

    assert asyncio.run(main.liveness()) == {
        "status": "ok",
        "api": "available",
    }
    assert "liveness" in (main.liveness.__doc__ or "").lower()
    assert "readiness" in (main.health.__doc__ or "").lower()
    assert "503" in (main.health.__doc__ or "")
