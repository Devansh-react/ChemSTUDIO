"""Indexing configuration, fingerprints, and deterministic chunk identities.

Anything that changes the bytes stored in ``document_embeddings`` belongs in
the fingerprint. Anything that changes parsed text or chunk boundaries is
tracked separately so a rebuild can reuse stored pages when only the embedding
model changed.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import re
from functools import lru_cache
from typing import Any, Iterable

from Config.settings import get_settings
from tools.retrieval.text_splitter import (
    CHUNK_OVERLAP,
    CHUNK_SIZE,
    CHUNKING_VERSION,
)

PREPROCESSING_VERSION = "normalise-whitespace-v1"
CHUNK_ID_VERSION = "deterministic-chunk-v2"

TOKEN_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9+.#=()\-]*")


def normalise_text(text: str) -> str:
    """Use one text representation for hashing, chunking, and retrieval."""
    return " ".join(text.split())


def tokenize(text: str) -> list[str]:
    """Chemistry-aware tokenizer used for token counts and FTS fallbacks."""
    return [token.lower() for token in TOKEN_PATTERN.findall(text)]


def count_tokens(text: str) -> int:
    """Return the actual tokenizer count used by this application.

    The embedding model's tokenizer is not exposed consistently across
    FastEmbed versions, so token budgeting uses the same chemistry-aware
    tokenizer as retrieval. It is deterministic and stored with the chunk.
    """
    return len(tokenize(text))


def chunk_content_hash(text: str) -> str:
    return hashlib.sha256(normalise_text(text).encode("utf-8")).hexdigest()


def build_deterministic_chunk_id(
    *,
    user_id: str,
    document_id: str,
    indexing_version: str,
    chunk_index: int,
    content_hash: str,
) -> str:
    """Create a chunk ID that can never collide across users or versions."""
    raw_key = "|".join(
        [
            str(user_id),
            str(document_id),
            str(indexing_version),
            str(chunk_index),
            str(content_hash),
            CHUNK_ID_VERSION,
        ]
    )
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def _parser_version() -> str:
    try:
        return f"pypdf-{importlib.metadata.version('pypdf')}"
    except importlib.metadata.PackageNotFoundError:
        return "pypdf-unknown"


@lru_cache(maxsize=1)
def indexing_configuration() -> dict[str, Any]:
    settings = get_settings()
    return {
        "chunk_id_version": CHUNK_ID_VERSION,
        "parser": "langchain-community-PyPDFLoader",
        "parser_version": _parser_version(),
        "preprocessing_version": PREPROCESSING_VERSION,
        "chunking_version": CHUNKING_VERSION,
        "chunk_size": CHUNK_SIZE,
        "chunk_overlap": CHUNK_OVERLAP,
        "embedding_model": settings.embedding_model,
        "embedding_model_revision": settings.embedding_model_revision,
        "embedding_dimension": settings.embedding_dimension,
        "embedding_provider": settings.embedding_provider,
    }


@lru_cache(maxsize=1)
def indexing_fingerprint() -> str:
    payload = json.dumps(
        indexing_configuration(), sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@lru_cache(maxsize=1)
def chunking_fingerprint() -> str:
    """Fingerprint of only the extraction/chunking portion of the config."""
    config = indexing_configuration()
    subset = {
        key: config[key]
        for key in (
            "parser",
            "parser_version",
            "preprocessing_version",
            "chunking_version",
            "chunk_size",
            "chunk_overlap",
        )
    }
    payload = json.dumps(subset, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def next_indexing_version(existing_versions: Iterable[str | None]) -> str:
    """Return the next monotonic ``vN`` version for one document."""
    highest = 0
    for value in existing_versions:
        if not value:
            continue
        match = re.fullmatch(r"v(\d+)", str(value))
        if match:
            highest = max(highest, int(match.group(1)))
    return f"v{highest + 1}"
