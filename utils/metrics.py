"""Small in-process metrics registry for health and operational monitoring.

This is intentionally dependency-free. It is not a replacement for Prometheus;
it provides bounded, process-local visibility that can be exported by a future
metrics middleware without changing call sites.
"""

from __future__ import annotations

import threading
from collections import defaultdict
from typing import Any


class MetricsRegistry:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counters: dict[str, float] = defaultdict(float)
        self._observations: dict[str, dict[str, float]] = {}

    @staticmethod
    def _key(name: str, labels: dict[str, Any] | None) -> str:
        if not labels:
            return name
        suffix = ",".join(
            f"{key}={value}" for key, value in sorted(labels.items())
        )
        return f"{name}{{{suffix}}}"

    def increment(
        self, name: str, value: float = 1.0, labels: dict[str, Any] | None = None
    ) -> None:
        key = self._key(name, labels)
        with self._lock:
            self._counters[key] += float(value)

    def observe(
        self,
        name: str,
        value: float,
        labels: dict[str, Any] | None = None,
    ) -> None:
        key = self._key(name, labels)
        value = float(value)
        with self._lock:
            entry = self._observations.get(key)
            if entry is None:
                self._observations[key] = {
                    "count": 1.0,
                    "sum": value,
                    "min": value,
                    "max": value,
                    "last": value,
                }
                return
            entry["count"] += 1.0
            entry["sum"] += value
            entry["min"] = min(entry["min"], value)
            entry["max"] = max(entry["max"], value)
            entry["last"] = value

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            counters = dict(self._counters)
            observations = {
                key: dict(value) for key, value in self._observations.items()
            }
        for entry in observations.values():
            if entry["count"]:
                entry["avg"] = entry["sum"] / entry["count"]
        return {"counters": counters, "observations": observations}

    def reset(self) -> None:
        with self._lock:
            self._counters.clear()
            self._observations.clear()


metrics = MetricsRegistry()
