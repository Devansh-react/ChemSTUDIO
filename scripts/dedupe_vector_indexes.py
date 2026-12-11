r"""Deduplicate existing Chroma and BM25 chunks after the content-ID fix.

This is a one-time maintenance script. Stop the API before applying it because
the BM25 index is an in-memory singleton loaded at startup.

Usage (PowerShell):
    .\.venv\Scripts\python.exe scripts\dedupe_vector_indexes.py
    .\.venv\Scripts\python.exe scripts\dedupe_vector_indexes.py --apply
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

from langchain_core.documents import Document
from sqlalchemy import create_engine, text

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from Config.settings import get_settings
from tools.retrieval.chroma_tool import DIRECTORY, build_chunk_id, _get_db


BM25_PATH = Path(os.getenv("BM25_INDEX_PATH", "database/bm25_index.json"))
if not BM25_PATH.is_absolute():
    BM25_PATH = ROOT / BM25_PATH


def _record_key(record: dict[str, Any]) -> tuple[str, int, int, str]:
    metadata = record["metadata"]
    checksum = str(
        metadata.get("document_checksum")
        or metadata.get("document_id")
        or ""
    )
    page = int(metadata.get("page", 0))
    chunk_index = int(metadata.get("chunk_index", 0))
    return checksum, page, chunk_index, record["new_id"]


def _load_chroma_records() -> list[dict[str, Any]]:
    db = _get_db()
    raw = db.get(include=["documents", "metadatas"])
    ids = raw.get("ids") or []
    documents = raw.get("documents") or []
    metadatas = raw.get("metadatas") or []

    records: list[dict[str, Any]] = []
    for old_id, content, metadata in zip(ids, documents, metadatas):
        metadata = dict(metadata or {})
        document = Document(
            page_content=content or "",
            metadata=metadata,
        )
        records.append(
            {
                "old_id": old_id,
                "content": content or "",
                "metadata": metadata,
                "new_id": build_chunk_id(document),
            }
        )
    return records


def _load_bm25_records() -> list[dict[str, Any]]:
    if not BM25_PATH.exists():
        return []

    data = json.loads(BM25_PATH.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError(f"Unexpected BM25 index format in {BM25_PATH}")

    records: list[dict[str, Any]] = []
    for index, record in enumerate(data):
        metadata = dict(record.get("metadata") or {})
        document = Document(
            page_content=record.get("content") or "",
            metadata=metadata,
        )
        records.append(
            {
                "index": index,
                "content": record.get("content") or "",
                "metadata": metadata,
                "new_id": build_chunk_id(document),
            }
        )
    return records


def _unique_records(
    records: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Keep one record per new content ID, preferring already-migrated IDs."""
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for record in records:
        grouped[record["new_id"]].append(record)

    kept: dict[str, dict[str, Any]] = {}
    for new_id, group in grouped.items():
        correct = [record for record in group if record.get("old_id") == new_id]
        kept[new_id] = correct[0] if correct else group[0]
    return kept


def _plan_chroma(records: list[dict[str, Any]]):
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for record in records:
        grouped[record["new_id"]].append(record)

    kept: dict[str, dict[str, Any]] = {}
    delete_ids: list[str] = []
    add_records: list[dict[str, Any]] = []

    for new_id, group in grouped.items():
        chosen = next(
            (record for record in group if record["old_id"] == new_id),
            group[0],
        )
        kept[new_id] = chosen

        if chosen["old_id"] != new_id:
            delete_ids.append(chosen["old_id"])
            add_records.append(chosen)

        for record in group:
            if record is not chosen:
                delete_ids.append(record["old_id"])

    return kept, list(dict.fromkeys(delete_ids)), add_records


def _backup(backup_root: Path) -> Path:
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = backup_root / f"vector-index-backup-{timestamp}"
    target.mkdir(parents=True, exist_ok=True)
    if Path(DIRECTORY).exists():
        shutil.copytree(DIRECTORY, target / "chroma")
    if BM25_PATH.exists():
        shutil.copy2(BM25_PATH, target / "bm25_index.json")
    return target


def _update_database_chunk_ids(
    kept: dict[str, dict[str, Any]],
) -> tuple[int, int]:
    """Update PostgreSQL chunk IDs where a matching vector record exists."""
    mapping: dict[tuple[str, int, int], str] = {}
    for new_id, record in kept.items():
        metadata = record["metadata"]
        checksum = str(
            metadata.get("document_checksum")
            or metadata.get("document_id")
            or ""
        )
        if not checksum:
            continue
        page = int(metadata.get("page", 0)) + 1
        chunk_index = int(metadata.get("chunk_index", 0))
        mapping[(checksum, page, chunk_index)] = new_id

    if not mapping:
        return 0, 0

    engine = create_engine(get_settings().database_url, pool_pre_ping=True)
    updated = 0
    unmatched = 0
    try:
        with engine.begin() as connection:
            rows = connection.execute(
                text(
                    "SELECT c.id, c.chunk_id, c.page_number, c.chunk_index, "
                    "d.checksum_sha256 "
                    "FROM document_chunks c "
                    "JOIN documents d ON d.id = c.document_id"
                )
            ).mappings().all()
            for row in rows:
                new_id = mapping.get(
                    (
                        row["checksum_sha256"],
                        int(row["page_number"]),
                        int(row["chunk_index"]),
                    )
                )
                if new_id is None:
                    unmatched += 1
                    continue
                if row["chunk_id"] != new_id:
                    connection.execute(
                        text(
                            "UPDATE document_chunks SET chunk_id = :chunk_id "
                            "WHERE id = :id"
                        ),
                        {"chunk_id": new_id, "id": row["id"]},
                    )
                    updated += 1
    finally:
        engine.dispose()
    return updated, unmatched


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Deduplicate and re-key existing vector chunks."
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Write changes. Without this flag the script only reports a plan.",
    )
    parser.add_argument(
        "--backup-dir",
        type=Path,
        default=ROOT / "test-results",
        help="Directory where the pre-change index backup is written.",
    )
    args = parser.parse_args()

    chroma_records = _load_chroma_records()
    bm25_records = _load_bm25_records()
    kept, delete_ids, add_records = _plan_chroma(chroma_records)
    unique_bm25 = _unique_records(bm25_records)

    print(f"Chroma records before: {len(chroma_records)}")
    print(f"Chroma unique content IDs: {len(kept)}")
    print(f"Chroma IDs to delete: {len(delete_ids)}")
    print(f"Chroma records to add with new IDs: {len(add_records)}")
    print(f"BM25 records before: {len(bm25_records)}")
    print(f"BM25 unique content IDs: {len(unique_bm25)}")

    if not args.apply:
        print("\nDry run only. Re-run with --apply to write changes.")
        return 0

    backup_path = _backup(args.backup_dir)
    print(f"\nBackup written to: {backup_path}")

    db = _get_db()
    if delete_ids:
        db.delete(ids=delete_ids)
    if add_records:
        documents = [
            Document(
                page_content=record["content"],
                metadata={
                    **record["metadata"],
                    "chunk_id": record["new_id"],
                },
            )
            for record in add_records
        ]
        db.add_documents(
            documents=documents,
            ids=[record["new_id"] for record in add_records],
        )

    bm25_payload = [
        {
            "chunk_id": new_id,
            "content": record["content"],
            "metadata": {
                **record["metadata"],
                "chunk_id": new_id,
            },
        }
        for new_id, record in unique_bm25.items()
    ]
    BM25_PATH.parent.mkdir(parents=True, exist_ok=True)
    temporary = BM25_PATH.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(bm25_payload, ensure_ascii=False),
        encoding="utf-8",
    )
    temporary.replace(BM25_PATH)

    # Prefer Chroma records when both engines have the same content, but use
    # BM25-only records too so a Chroma-only outage cannot leave stale DB IDs.
    database_records = dict(unique_bm25)
    database_records.update(kept)
    updated, unmatched = _update_database_chunk_ids(database_records)

    print(f"Chroma records after: {len(_get_db().get(include=[]).get('ids', []))}")
    print(f"BM25 records after: {len(bm25_payload)}")
    print(f"Database chunk IDs updated: {updated}")
    print(f"Database chunk IDs without a vector match: {unmatched}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
