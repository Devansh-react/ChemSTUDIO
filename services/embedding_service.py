"""Embedding providers used by ingestion and retrieval.

The production provider is FastEmbed with ``BAAI/bge-small-en-v1.5``. Tests use
a deterministic hashing provider so indexing/retrieval integration tests do
not depend on a model download. Both providers expose the same small interface
and validate the configured dimension before vectors reach PostgreSQL.
"""

from __future__ import annotations

import hashlib
import logging
import time
from functools import lru_cache
from typing import Sequence

import numpy as np

from Config.settings import get_settings
from services.indexing_config import count_tokens, tokenize
from utils.metrics import metrics


logger = logging.getLogger(__name__)


class EmbeddingDimensionError(ValueError):
    """Raised when a provider returns a vector of the wrong size."""


class EmbeddingService:
    def __init__(self) -> None:
        settings = get_settings()
        self.provider_name = settings.embedding_provider.lower().strip()
        self.model_name = settings.embedding_model
        self.model_revision = settings.embedding_model_revision
        self.dimension = settings.embedding_dimension
        self._backend = None

    @property
    def backend(self):
        if self._backend is None:
            if self.provider_name == "deterministic":
                self._backend = _DeterministicEmbeddings(self.dimension)
            elif self.provider_name == "fastembed":
                # Lazy import: API startup must not download a model.
                from langchain_community.embeddings import FastEmbedEmbeddings

                self._backend = FastEmbedEmbeddings(model_name=self.model_name)
            else:
                raise ValueError(
                    f"Unsupported EMBEDDING_PROVIDER: {self.provider_name}"
                )
        return self._backend

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []
        started = time.perf_counter()
        labels = {"provider": self.provider_name, "operation": "documents"}
        try:
            vectors = self.backend.embed_documents(list(texts))
            validated = [self._validate(vector) for vector in vectors]
        except Exception:
            metrics.increment("embedding.errors", labels=labels)
            metrics.observe(
                "embedding.latency_seconds",
                time.perf_counter() - started,
                labels={**labels, "outcome": "error"},
            )
            logger.exception(
                "embedding_generation_failed",
                extra={"embedding_model": self.model_name},
            )
            raise
        elapsed = time.perf_counter() - started
        metrics.increment("embedding.batches", labels=labels)
        metrics.increment("embedding.documents", len(validated), labels=labels)
        metrics.observe(
            "embedding.latency_seconds",
            elapsed,
            labels={**labels, "outcome": "ok"},
        )
        logger.info(
            "embedding_documents_generated",
            extra={
                "embedding_model": self.model_name,
                "chunk_count": len(validated),
                "duration_ms": round(elapsed * 1000, 2),
            },
        )
        return validated

    def embed_query(self, text: str) -> list[float]:
        started = time.perf_counter()
        labels = {"provider": self.provider_name, "operation": "query"}
        try:
            vector = self.backend.embed_query(text)
            validated = self._validate(vector)
        except Exception:
            metrics.increment("embedding.errors", labels=labels)
            metrics.observe(
                "embedding.latency_seconds",
                time.perf_counter() - started,
                labels={**labels, "outcome": "error"},
            )
            logger.exception(
                "embedding_query_failed",
                extra={"embedding_model": self.model_name},
            )
            raise
        elapsed = time.perf_counter() - started
        metrics.increment("embedding.queries", labels=labels)
        metrics.observe(
            "embedding.latency_seconds",
            elapsed,
            labels={**labels, "outcome": "ok"},
        )
        logger.info(
            "embedding_query_generated",
            extra={
                "embedding_model": self.model_name,
                "duration_ms": round(elapsed * 1000, 2),
            },
        )
        return validated

    def _validate(self, vector: Sequence[float]) -> list[float]:
        if len(vector) != self.dimension:
            raise EmbeddingDimensionError(
                f"Embedding provider {self.provider_name}/{self.model_name} "
                f"returned dimension {len(vector)}; configured dimension is "
                f"{self.dimension}."
            )
        return [float(value) for value in vector]

    def identity(self) -> dict[str, str | int]:
        return {
            "embedding_model": self.model_name,
            "embedding_model_revision": self.model_revision,
            "embedding_dimension": self.dimension,
        }

    @staticmethod
    def count_tokens(text: str) -> int:
        return count_tokens(text)

    @staticmethod
    def tokenize(text: str) -> list[str]:
        return tokenize(text)


class _DeterministicEmbeddings:
    """Stable hashing embeddings for tests and offline validation.

    It is deliberately not presented as a semantic model. Tests that need
    ranking assert on PostgreSQL full-text search, while dense retrieval is
    checked for scoping, metadata and deterministic storage.
    """

    def __init__(self, dimension: int) -> None:
        self.dimension = dimension

    def _embed(self, text: str) -> list[float]:
        vector = np.zeros(self.dimension, dtype=np.float64)
        tokens = tokenize(text) or ["<empty>"]
        for token in tokens:
            digest = hashlib.blake2b(
                token.encode("utf-8"), digest_size=16
            ).digest()
            for offset in range(0, len(digest), 4):
                bucket = int.from_bytes(digest[offset : offset + 4], "big")
                index = bucket % self.dimension
                sign = 1.0 if (bucket >> 31) & 1 else -1.0
                vector[index] += sign
        norm = float(np.linalg.norm(vector))
        if norm == 0:
            vector[0] = 1.0
            norm = 1.0
        return (vector / norm).astype(float).tolist()

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self._embed(text) for text in texts]

    def embed_query(self, text: str) -> list[float]:
        return self._embed(text)


@lru_cache(maxsize=1)
def get_embedding_service() -> EmbeddingService:
    return EmbeddingService()
