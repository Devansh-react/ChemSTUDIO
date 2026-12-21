"""Deterministic QA-to-chunk labelling for the Golden Dataset.

The paper PDF has no machine-readable question/answer annotations. Retrieval
labels are therefore derived from the exact source passage stored in
``retrieval_qa.json``: the passage is located in the ingested page text and
every chunk that overlaps that character span becomes a relevant chunk.

The mapping is deliberately deterministic and fails loudly. It never guesses a
label from keyword overlap, so reported retrieval metrics cannot be inflated by
a mislabelled question.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import Any


def squash(value: str) -> str:
    """Lowercase text and remove whitespace for PDF-spacing-insensitive matching."""
    return re.sub(r"\s+", "", value).lower()


def _chunk_text(chunk: Mapping[str, Any]) -> str:
    for key in ("text", "chunk_text", "content"):
        value = chunk.get(key)
        if value:
            return str(value)
    raise ValueError(f"Chunk has no text field: {chunk!r}")


def _chunk_page(chunk: Mapping[str, Any]) -> int:
    for key in ("page_number", "page"):
        value = chunk.get(key)
        if value is not None:
            return int(value) + (1 if key == "page" else 0)
    raise ValueError(f"Chunk has no page number: {chunk!r}")


def locate_chunk_ids(
    chunks: Sequence[Mapping[str, Any]],
    *,
    page: int,
    passage: str,
) -> list[str]:
    """Return chunk IDs overlapping ``passage`` on ``page``.

    Chunks are concatenated in ``chunk_index`` order to reconstruct the page
    text the splitter saw. Each chunk's character span is located sequentially
    so overlapping chunks still map to the correct offsets. A direct per-chunk
    search is used as a fallback for splitters that trim boundaries.
    """
    page_chunks = sorted(
        (chunk for chunk in chunks if _chunk_page(chunk) == page),
        key=lambda chunk: int(chunk.get("chunk_index", 0)),
    )
    if not page_chunks:
        raise ValueError(f"No ingested chunks for PDF page {page}.")

    page_text_parts: list[str] = []
    spans: list[tuple[Mapping[str, Any], int, int]] = []
    offset = 0
    for chunk in page_chunks:
        text = _chunk_text(chunk)
        squashed = squash(text)
        start = offset
        end = start + len(squashed)
        spans.append((chunk, start, end))
        page_text_parts.append(text)
        offset = end

    page_squashed = squash("".join(page_text_parts))
    needle = squash(passage)
    passage_start = page_squashed.find(needle)
    if passage_start < 0:
        # Fall back to a single-chunk exact match. This also produces a clearer
        # message when a passage genuinely does not exist in the index.
        direct = [
            str(chunk["chunk_id"])
            for chunk in page_chunks
            if needle in squash(_chunk_text(chunk))
        ]
        if direct:
            return direct
        raise ValueError(
            f"Passage not found on PDF page {page}: {passage!r}"
        )

    passage_end = passage_start + len(needle)
    hits = [
        str(chunk["chunk_id"])
        for chunk, chunk_start, chunk_end in spans
        if chunk_start < passage_end and chunk_end > passage_start
    ]
    if not hits:
        raise ValueError(
            f"Passage on PDF page {page} did not overlap any chunk: {passage!r}"
        )
    return hits


def build_cases(
    qa_items: Sequence[Mapping[str, Any]],
    chunks: Sequence[Mapping[str, Any]],
    *,
    user_id: str,
    document_ids: Sequence[str],
) -> list[dict[str, Any]]:
    """Build retrieval cases with exact chunk labels for every QA item."""
    cases: list[dict[str, Any]] = []
    for item in qa_items:
        relevant = locate_chunk_ids(
            chunks,
            page=int(item["source_page"]),
            passage=str(item["source_passage"]),
        )
        cases.append(
            {
                "case_id": str(item["question_id"]),
                "query": str(item["question"]),
                "relevant_chunk_ids": relevant,
                "user_id": str(user_id),
                "document_ids": [str(value) for value in document_ids],
            }
        )
    return cases


def coverage_by_page(
    cases: Sequence[Mapping[str, Any]],
    chunks: Sequence[Mapping[str, Any]],
) -> dict[int, int]:
    """Count relevant labels per PDF page (diagnostic helper)."""
    chunk_pages = {
        str(chunk["chunk_id"]): _chunk_page(chunk) for chunk in chunks
    }
    counts: dict[int, int] = defaultdict(int)
    for case in cases:
        for chunk_id in case["relevant_chunk_ids"]:
            counts[chunk_pages[chunk_id]] += 1
    return dict(sorted(counts.items()))
