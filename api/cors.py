"""Exact-origin CORS configuration helpers.

Origins come from ``CORS_ORIGINS`` as a comma-separated list of exact
scheme+host+port origins. Wildcards are never allowed because the API uses
``allow_credentials=False`` and header-based API keys.
"""

from __future__ import annotations

from Config.settings import get_settings


def parse_cors_origins(raw: str | None) -> list[str]:
    """Split, trim, de-duplicate, and reject wildcard CORS origins."""
    origins: list[str] = []
    for item in (raw or "").split(","):
        origin = item.strip()
        if not origin or origin == "*" or origin in origins:
            continue
        origins.append(origin)
    return origins


def configured_cors_origins() -> list[str]:
    return parse_cors_origins(get_settings().cors_origins)


def cors_headers_for_origin(origin: str | None) -> dict[str, str]:
    """Return CORS response headers only for an exactly configured origin."""
    if not origin or origin not in configured_cors_origins():
        return {}
    return {
        "Access-Control-Allow-Origin": origin,
        "Vary": "Origin",
    }
