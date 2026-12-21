"""Unit tests for startup LLM provider-key validation."""

from __future__ import annotations

import pytest

from Config.provider_keys import (
    ProviderKeyConfigurationError,
    ensure_provider_keys,
    normalize_provider_keys,
    validate_provider_keys,
)


def test_missing_keys_produce_a_sanitized_failure_report():
    report = normalize_provider_keys({})

    assert report["ok"] is False
    assert report["configured_providers"] == []
    assert report["providers"]["nemotron"]["configured"] is False
    assert report["providers"]["mistral"]["configured"] is False
    assert any("No LLM provider API key" in error for error in report["errors"])


def test_key_whitespace_is_trimmed_in_place():
    env = {"NEMOTRON_API_KEY": "  test-nemotron-key  "}

    report = normalize_provider_keys(env)

    assert report["ok"] is True
    assert report["configured_providers"] == ["nemotron"]
    assert report["providers"]["nemotron"]["trimmed"] is True
    assert env["NEMOTRON_API_KEY"] == "test-nemotron-key"
    assert "test-nemotron-key" not in repr(report)


def test_whitespace_only_key_is_rejected():
    env = {"MISTRAL_API_KEY": "   "}

    report = normalize_provider_keys(env)

    assert report["ok"] is False
    assert report["providers"]["mistral"]["configured"] is False
    assert any("MISTRAL_API_KEY is empty" in error for error in report["errors"])


def test_either_provider_is_enough():
    report = validate_provider_keys({"MISTRAL_API_KEY": "key"})

    assert report["ok"] is True
    assert report["configured_providers"] == ["mistral"]


def test_require_mode_raises_without_configured_key():
    with pytest.raises(ProviderKeyConfigurationError) as error:
        validate_provider_keys({"REQUIRE_LLM_API_KEYS": "1"})

    assert "LLM provider API key validation failed" in str(error.value)


def test_require_mode_is_skipped_when_a_key_exists():
    report = validate_provider_keys(
        {
            "REQUIRE_LLM_API_KEYS": "true",
            "NEMOTRON_API_KEY": "key",
        }
    )

    assert report["ok"] is True


def test_startup_check_warns_without_failing_by_default():
    report = ensure_provider_keys({})

    assert report["ok"] is False


def test_startup_check_can_be_made_fatal():
    with pytest.raises(ProviderKeyConfigurationError):
        ensure_provider_keys({"REQUIRE_LLM_API_KEYS": "1"})
