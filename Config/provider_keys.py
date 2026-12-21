"""LLM provider-key validation used at API startup and in CI.

Reports and exceptions contain provider names and variable names only. Key
values must never be logged, stored in a report, or included in an error.
"""

from __future__ import annotations

import logging
import os
from typing import Mapping, MutableMapping

PROVIDER_ENV_VARS = {
    "nemotron": "NEMOTRON_API_KEY",
    "mistral": "MISTRAL_API_KEY",
}

REQUIRE_ENV_VAR = "REQUIRE_LLM_API_KEYS"
_TRUE_VALUES = {"1", "true", "yes", "on"}

logger = logging.getLogger(__name__)


class ProviderKeyConfigurationError(RuntimeError):
    """Raised when provider keys are required but none is usable."""


def _is_true(value: str | None) -> bool:
    return (value or "").strip().lower() in _TRUE_VALUES


def normalize_provider_keys(
    env: MutableMapping[str, str] | Mapping[str, str] | None = None,
) -> dict:
    """Trim provider keys in place and return a sanitized validation report.

    A key is considered configured when it contains non-whitespace content
    after trimming. Surrounding whitespace is removed automatically so a
    copy/paste-mangled key cannot silently disable every provider.
    """
    target = os.environ if env is None else env
    providers: dict[str, dict[str, bool]] = {}
    warnings: list[str] = []
    errors: list[str] = []

    for provider, variable in PROVIDER_ENV_VARS.items():
        raw = target.get(variable)
        if raw is None:
            providers[provider] = {"configured": False, "trimmed": False}
            continue

        normalized = raw.strip()
        trimmed = normalized != raw
        if trimmed:
            try:
                target[variable] = normalized
            except TypeError:
                # Read-only mappings still get a useful validation report.
                pass
            warnings.append(
                f"{variable} had surrounding whitespace and was normalized."
            )

        if not normalized:
            providers[provider] = {"configured": False, "trimmed": trimmed}
            errors.append(f"{variable} is empty after trimming.")
            continue

        providers[provider] = {"configured": True, "trimmed": trimmed}

    configured = [
        provider
        for provider, state in providers.items()
        if state["configured"]
    ]
    if not configured:
        errors.append("No LLM provider API key is configured.")

    return {
        "ok": bool(configured),
        "configured_providers": configured,
        "providers": providers,
        "warnings": warnings,
        "errors": errors,
    }


def validate_provider_keys(
    env: MutableMapping[str, str] | Mapping[str, str] | None = None,
    require: bool | None = None,
) -> dict:
    """Validate provider keys, optionally failing when none is configured."""
    target = os.environ if env is None else env
    if require is None:
        require = _is_true(target.get(REQUIRE_ENV_VAR))

    report = normalize_provider_keys(target)
    if require and not report["ok"]:
        raise ProviderKeyConfigurationError(
            "LLM provider API key validation failed. Configure "
            "NEMOTRON_API_KEY or MISTRAL_API_KEY."
        )
    return report


def ensure_provider_keys(
    env: MutableMapping[str, str] | Mapping[str, str] | None = None,
) -> dict:
    """Run startup validation and log only sanitized diagnostics.

    Startup warns by default so local development and CI can run without
    paid provider credentials. Set ``REQUIRE_LLM_API_KEYS=1`` (or ``true``)
    to make a missing key a fatal startup error.
    """
    if env is None:
        try:
            from dotenv import load_dotenv

            load_dotenv()
        except ImportError:  # pragma: no cover - dependency is declared
            pass

    report = validate_provider_keys(env)
    if report["ok"]:
        logger.info(
            "LLM provider keys validated for: %s",
            ", ".join(report["configured_providers"]),
        )
    else:
        logger.warning(
            "No usable LLM provider API key found; LLM fallback is disabled."
        )
    for warning in report["warnings"]:
        logger.warning("%s", warning)
    return report
