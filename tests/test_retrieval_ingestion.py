"""Unit tests for PDF chunking, stable IDs, and RRF fusion."""

from __future__ import annotations

from pathlib import Path

import pytest
from langchain_core.documents import Document

import tools.retrieval.RAG_tool as rag
from tools.retrieval.chroma_tool import build_chunk_id
from tools.retrieval.text_splitter import split_documents


PDF_FIXTURE = Path(__file__).parents[1] / "test_literature.pdf"


def _page(text: str, page: int = 0) -> Document:
    return Document(
        page_content=text,
        metadata={
            "source": str(PDF_FIXTURE),
            "pdf_name": PDF_FIXTURE.name,
            "page": page,
        },
    )


def test_split_documents_adds_chunk_metadata():
    chunks = split_documents([_page("word " * 700)])

    assert len(chunks) >= 2
    assert [chunk.metadata["chunk_index"] for chunk in chunks] == list(
        range(len(chunks))
    )
    assert all(chunk.metadata["page"] == 0 for chunk in chunks)
    assert all(chunk.metadata["chunk_char_count"] > 0 for chunk in chunks)


def test_build_chunk_id_is_stable_and_content_sensitive():
    first = build_chunk_id(_page("SN2 reactions prefer DMF."))
    second = build_chunk_id(_page("SN2 reactions prefer DMF."))
    changed = build_chunk_id(_page("SN1 reactions prefer water."))

    assert first == second
    assert first != changed
    assert len(first) == 64


def test_ingest_pdf_attaches_stable_chunk_identity(monkeypatch: pytest.MonkeyPatch):
    captured: dict[str, list[Document]] = {}

    def fake_chroma(chunks):
        captured["chroma"] = chunks
        return {"received": len(chunks), "indexed": len(chunks), "skipped": 0}

    def fake_bm25(chunks):
        captured["bm25"] = chunks
        return {"received": len(chunks), "indexed": len(chunks), "skipped": 0}

    monkeypatch.setattr(rag, "add_to_chroma", fake_chroma)
    monkeypatch.setattr(rag, "add_to_bm25", fake_bm25)

    result = rag.ingest_pdf(str(PDF_FIXTURE))
    chunk = result["chunks"][0]

    assert result["chunks_created"] >= 1
    assert chunk.metadata["chunk_id"]
    assert len(chunk.metadata["chunk_id"]) == 64
    assert len(chunk.metadata["content_hash"]) == 64
    assert chunk.metadata["document_id"] == result["document_id"]
    assert captured["chroma"] is captured["bm25"]
    assert "SN2" in chunk.page_content


def test_ingest_pdf_rejects_missing_file():
    with pytest.raises(FileNotFoundError):
        rag.ingest_pdf("definitely-not-here.pdf")


def _candidate(chunk_id: str) -> dict:
    return {
        "chunk_id": chunk_id,
        "content": f"content-{chunk_id}",
        "metadata": {"pdf_name": "test.pdf", "page": 1},
    }


def test_reciprocal_rank_fusion_rewards_consensus():
    fused = rag.reciprocal_rank_fusion(
        [
            ("dense", [_candidate("a"), _candidate("b")]),
            ("sparse", [_candidate("b"), _candidate("c")]),
        ]
    )

    assert [candidate["chunk_id"] for candidate in fused][0] == "b"
    assert {candidate["chunk_id"] for candidate in fused} == {"a", "b", "c"}

    by_id = {candidate["chunk_id"]: candidate for candidate in fused}
    assert by_id["b"]["dense_rank"] == 2
    assert by_id["b"]["bm25_rank"] == 1
    assert by_id["a"]["bm25_rank"] is None


def test_reciprocal_rank_fusion_honours_limit():
    fused = rag.reciprocal_rank_fusion(
        [("dense", [_candidate(str(index)) for index in range(10)])],
        limit=3,
    )

    assert len(fused) == 3
    assert [candidate["rank"] for candidate in fused] == [1, 2, 3]
