"""Operational health helpers for storage, embeddings, and metrics."""

from __future__ import annotations

import asyncio
import os
import shutil
import time
from pathlib import Path
from typing import Any

from Config.settings import get_settings
from services.embedding_service import get_embedding_service
from utils.metrics import metrics


_storage_cache: dict[str, Any] | None = None
_storage_cache_at: float = 0.0


def _upload_root() -> Path:
    settings = get_settings()
    configured = os.getenv("CHEMSTUDIO_UPLOAD_DIRECTORY", settings.upload_directory)
    return Path(configured).expanduser().resolve()


def _scan_storage() -> dict[str, Any]:
    root = _upload_root()
    result: dict[str, Any] = {
        "available": False,
        "exists": root.exists(),
        "writable": False,
        "file_count": 0,
        "total_bytes": 0,
        "disk_free_bytes": None,
        "detail": None,
    }
    try:
        result["writable"] = root.exists() and os.access(root, os.W_OK)
        if root.exists():
            for directory, _, files in os.walk(root):
                for name in files:
                    path = Path(directory) / name
                    try:
                        result["file_count"] += 1
                        result["total_bytes"] += path.stat().st_size
                    except OSError:
                        continue
            usage = shutil.disk_usage(root)
            result["disk_free_bytes"] = int(usage.free)
        result["available"] = bool(result["exists"] and result["writable"])
        if not result["available"]:
            result["detail"] = "Upload storage is missing or not writable."
    except Exception:
        result["available"] = False
        result["detail"] = "Upload storage health check failed."
    return result


async def check_storage_health() -> dict[str, Any]:
    """Return cached upload-storage statistics without blocking the event loop."""
    global _storage_cache, _storage_cache_at
    settings = get_settings()
    ttl = max(0, int(settings.health_storage_cache_seconds))
    now = time.monotonic()
    if _storage_cache is not None and now - _storage_cache_at <= ttl:
        return dict(_storage_cache)
    result = await asyncio.to_thread(_scan_storage)
    _storage_cache = result
    _storage_cache_at = now
    return dict(result)


def embedding_health() -> dict[str, Any]:
    service = get_embedding_service()
    supported = service.provider_name in {"fastembed", "deterministic"}
    return {
        "available": supported,
        "provider": service.provider_name,
        "model": service.model_name,
        "revision": service.model_revision,
        "dimension": service.dimension,
        "detail": None
        if supported
        else "Unsupported EMBEDDING_PROVIDER configuration.",
    }


def metrics_snapshot() -> dict[str, Any]:
    return metrics.snapshot()
