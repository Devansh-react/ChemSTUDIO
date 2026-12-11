r"""Clean stale test data and consolidate duplicate document records.

The script is a dry run by default. It will:

* delete users whose e-mail starts with a test prefix and is older than the
  configured age (``--older-than-days``);
* consolidate live duplicate ``(user_id, checksum_sha256)`` documents into
  the most useful row (completed, most chunks, newest), re-pointing workflow
  references first;
* delete stale failed/pending documents that have no usable chunks;
* create the partial unique index that prevents live duplicates;
* remove upload files that are no longer referenced by any document.

Usage (PowerShell):
    .\.venv\Scripts\python.exe scripts\cleanup_stale_data.py
    .\.venv\Scripts\python.exe scripts\cleanup_stale_data.py --apply
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from Config.settings import get_settings

DEFAULT_TEST_PREFIXES = ("e2e_", "pytest_", "trace_", "test")
UNIQUE_INDEX_NAME = "uq_documents_user_checksum_active"
UNIQUE_INDEX_SQL = f"""
CREATE UNIQUE INDEX IF NOT EXISTS {UNIQUE_INDEX_NAME}
ON documents (user_id, checksum_sha256)
WHERE deleted_at IS NULL
"""


def _database_url(explicit: str | None) -> str:
    return explicit or os.getenv("DATABASE_URL") or get_settings().database_url


def _upload_root(explicit: str | None) -> Path:
    configured = (
        explicit
        or os.getenv("CHEMSTUDIO_UPLOAD_DIRECTORY")
        or get_settings().upload_directory
    )
    path = Path(configured).expanduser()
    if not path.is_absolute():
        path = ROOT / path
    return path.resolve()


def _as_utc(value: datetime | None) -> datetime:
    if value is None:
        return datetime.min.replace(tzinfo=timezone.utc)
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _score(document: dict[str, Any]) -> tuple:
    """Choose the most useful row: completed, chunked, then newest."""
    return (
        1 if document["ingestion_status"] == "completed" else 0,
        1 if int(document["chunk_count"] or 0) > 0 else 0,
        int(document["chunk_count"] or 0),
        _as_utc(document["created_at"]).timestamp(),
    )


def _stale_users(
    conn, prefixes: tuple[str, ...], cutoff: datetime
) -> list[dict[str, Any]]:
    rows = conn.execute(
        text("SELECT id, email, created_at FROM users ORDER BY email")
    ).mappings().all()
    lowered = tuple(prefix.lower() for prefix in prefixes)
    return [
        dict(row)
        for row in rows
        if row["email"].lower().startswith(lowered)
        and _as_utc(row["created_at"]) < cutoff
    ]


def _duplicate_groups(conn) -> list[list[dict[str, Any]]]:
    rows = conn.execute(
        text(
            "SELECT id, user_id, checksum_sha256, object_key, filename, "
            "ingestion_status, chunk_count, created_at "
            "FROM documents WHERE deleted_at IS NULL "
            "ORDER BY user_id, checksum_sha256, created_at"
        )
    ).mappings().all()
    grouped: dict[tuple, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        grouped[(row["user_id"], row["checksum_sha256"])].append(dict(row))
    return [group for group in grouped.values() if len(group) > 1]


def _stale_incomplete_documents(
    conn, cutoff: datetime, excluded_user_ids: list[UUID]
) -> list[dict[str, Any]]:
    params: dict[str, Any] = {"cutoff": cutoff}
    exclusion = ""
    if excluded_user_ids:
        exclusion = "AND user_id <> ALL(:excluded_users)"
        params["excluded_users"] = excluded_user_ids

    rows = conn.execute(
        text(
            "SELECT id, user_id, filename, object_key, ingestion_status, "
            "chunk_count, created_at FROM documents "
            "WHERE deleted_at IS NULL "
            "AND ingestion_status IN ('failed', 'pending') "
            "AND created_at < :cutoff "
            f"{exclusion} "
            "ORDER BY created_at"
        ),
        params,
    ).mappings().all()
    return [dict(row) for row in rows]


def _merge_documents(conn, keeper_id: UUID, duplicate_id: UUID) -> None:
    params = {"keep": keeper_id, "duplicate": duplicate_id}
    conn.execute(
        text(
            "DELETE FROM workflow_run_documents duplicate "
            "USING workflow_run_documents keeper "
            "WHERE duplicate.document_id = :duplicate "
            "AND keeper.document_id = :keep "
            "AND duplicate.workflow_run_id = keeper.workflow_run_id"
        ),
        params,
    )
    conn.execute(
        text(
            "UPDATE workflow_run_documents SET document_id = :keep "
            "WHERE document_id = :duplicate"
        ),
        params,
    )
    # Keep chunks that only exist on the duplicate row before it cascades.
    conn.execute(
        text(
            "UPDATE document_chunks chunk SET document_id = :keep "
            "WHERE chunk.document_id = :duplicate "
            "AND NOT EXISTS ("
            "  SELECT 1 FROM document_chunks kept "
            "  WHERE kept.document_id = :keep "
            "  AND kept.chunk_index = chunk.chunk_index"
            ")"
        ),
        params,
    )
    conn.execute(
        text("DELETE FROM documents WHERE id = :duplicate"),
        params,
    )


def _delete_documents(conn, document_ids: list[UUID]) -> None:
    if not document_ids:
        return
    conn.execute(
        text(
            "DELETE FROM workflow_run_documents "
            "WHERE document_id = ANY(:document_ids)"
        ),
        {"document_ids": document_ids},
    )
    conn.execute(
        text("DELETE FROM documents WHERE id = ANY(:document_ids)"),
        {"document_ids": document_ids},
    )


def _delete_users(conn, user_ids: list[UUID]) -> None:
    if not user_ids:
        return
    params = {"user_ids": user_ids}
    # A run owned by another account may still reference one of these docs.
    conn.execute(
        text(
            "DELETE FROM workflow_run_documents link "
            "USING documents document "
            "WHERE link.document_id = document.id "
            "AND document.user_id = ANY(:user_ids)"
        ),
        params,
    )
    conn.execute(
        text("DELETE FROM workflow_runs WHERE user_id = ANY(:user_ids)"),
        params,
    )
    conn.execute(
        text("DELETE FROM users WHERE id = ANY(:user_ids)"),
        params,
    )


def _normalise_object_key(value: str) -> str:
    return value.replace("\\", "/").rstrip("/")


def _referenced_files(
    conn, upload_root: Path, excluded_user_ids: list[UUID]
) -> set[str]:
    params: dict[str, Any] = {}
    exclusion = ""
    if excluded_user_ids:
        exclusion = "WHERE user_id <> ALL(:excluded_users)"
        params["excluded_users"] = excluded_user_ids

    object_keys = conn.execute(
        text(f"SELECT object_key FROM documents {exclusion}"), params
    ).scalars().all()

    referenced: set[str] = set()
    for key in object_keys:
        if not key:
            continue
        normalised = _normalise_object_key(str(key))
        referenced.add(normalised)
        referenced.add(normalised.rsplit("/", 1)[-1])
        try:
            path = Path(str(key))
            if path.is_absolute():
                referenced.add(str(path.resolve()).replace("\\", "/"))
        except OSError:
            pass
    return referenced


def _orphan_files(
    conn,
    upload_root: Path,
    excluded_user_ids: list[UUID],
) -> list[Path]:
    if not upload_root.exists():
        return []

    referenced = _referenced_files(conn, upload_root, excluded_user_ids)
    orphans: list[Path] = []
    for file in sorted(upload_root.rglob("*")):
        if not file.is_file():
            continue
        relative = file.relative_to(upload_root).as_posix()
        normalised = str(file.resolve()).replace("\\", "/")
        if any(
            key == relative
            or key.endswith("/" + relative)
            or key == normalised
            or key.rsplit("/", 1)[-1] == file.name
            for key in referenced
        ):
            continue
        orphans.append(file)
    return orphans


def _remove_empty_directories(upload_root: Path) -> int:
    removed = 0
    directories = sorted(
        (path for path in upload_root.rglob("*") if path.is_dir()),
        key=lambda path: len(path.parts),
        reverse=True,
    )
    for directory in directories:
        try:
            directory.rmdir()
            removed += 1
        except OSError:
            pass
    return removed


def _json_default(value: Any):
    if isinstance(value, (datetime, UUID)):
        return str(value)
    raise TypeError(f"Cannot serialize {type(value).__name__}")


def _write_backup(
    backup_root: Path,
    stale_users: list[dict[str, Any]],
    duplicate_groups: list[list[dict[str, Any]]],
    stale_documents: list[dict[str, Any]],
) -> Path:
    backup_root.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = backup_root / f"cleanup-backup-{timestamp}.json"
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "stale_users": stale_users,
        "duplicate_documents": duplicate_groups,
        "stale_documents": stale_documents,
    }
    target.write_text(
        json.dumps(payload, indent=2, default=_json_default),
        encoding="utf-8",
    )
    return target


def _unique_index_exists(conn) -> bool:
    return bool(
        conn.execute(
            text(
                "SELECT 1 FROM pg_indexes "
                "WHERE schemaname = 'public' AND indexname = :name"
            ),
            {"name": UNIQUE_INDEX_NAME},
        ).scalar()
    )


def _remaining_checksums(
    conn, excluded_user_ids: list[UUID]
) -> set[str]:
    params: dict[str, Any] = {}
    exclusion = ""
    if excluded_user_ids:
        exclusion = "AND user_id <> ALL(:excluded_users)"
        params["excluded_users"] = excluded_user_ids

    rows = conn.execute(
        text(
            "SELECT DISTINCT checksum_sha256 FROM documents "
            "WHERE deleted_at IS NULL "
            f"{exclusion}"
        ),
        params,
    ).scalars().all()
    return {str(row) for row in rows}


def _bm25_path() -> Path:
    configured = os.getenv("BM25_INDEX_PATH") or get_settings().bm25_index_path
    path = Path(configured)
    if not path.is_absolute():
        path = ROOT / path
    return path


def _vector_checksum(metadata: dict[str, Any]) -> str:
    return str(
        metadata.get("document_checksum")
        or metadata.get("document_id")
        or ""
    ).strip()


def _plan_orphan_vectors(remaining_checksums: set[str]) -> dict[str, int]:
    path = _bm25_path()
    bm25_records: list[dict[str, Any]] = []
    if path.exists():
        payload = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(payload, list):
            bm25_records = payload
    bm25_orphans = sum(
        1
        for record in bm25_records
        if _vector_checksum(record.get("metadata") or {})
        and _vector_checksum(record.get("metadata") or {})
        not in remaining_checksums
    )

    from tools.retrieval.chroma_tool import _get_db

    db = _get_db()
    raw = db.get(include=["metadatas"])
    chroma_orphans = sum(
        1
        for metadata in raw.get("metadatas") or []
        if _vector_checksum(metadata or {})
        and _vector_checksum(metadata or {}) not in remaining_checksums
    )
    return {"bm25": bm25_orphans, "chroma": chroma_orphans}


def _purge_orphan_vectors(
    remaining_checksums: set[str],
) -> dict[str, int]:
    path = _bm25_path()
    removed_bm25 = 0
    if path.exists():
        payload = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(payload, list):
            kept = []
            for record in payload:
                metadata = record.get("metadata") or {}
                identity = _vector_checksum(metadata)
                if identity and identity not in remaining_checksums:
                    removed_bm25 += 1
                    continue
                kept.append(record)
            if removed_bm25:
                temporary = path.with_suffix(".tmp")
                temporary.write_text(
                    json.dumps(kept, ensure_ascii=False),
                    encoding="utf-8",
                )
                temporary.replace(path)

    from tools.retrieval.chroma_tool import _get_db

    db = _get_db()
    raw = db.get(include=["metadatas"])
    stale_ids = [
        chunk_id
        for chunk_id, metadata in zip(
            raw.get("ids") or [], raw.get("metadatas") or []
        )
        if _vector_checksum(metadata or {})
        and _vector_checksum(metadata or {}) not in remaining_checksums
    ]
    if stale_ids:
        db.delete(ids=stale_ids)

    return {"bm25": removed_bm25, "chroma": len(stale_ids)}


def _describe_documents(documents: list[dict[str, Any]]) -> str:
    return ", ".join(
        f"{document['id']} ({document['ingestion_status']}, "
        f"{document['chunk_count']} chunks)"
        for document in documents
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Delete stale test users/documents, consolidate duplicate "
            "documents, add the live-document unique index, and remove "
            "orphan upload files."
        )
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Write changes. Without this flag the script only reports a plan.",
    )
    parser.add_argument(
        "--older-than-days",
        type=int,
        default=7,
        help="Only delete test users/documents older than this many days.",
    )
    parser.add_argument(
        "--test-email-prefix",
        action="append",
        dest="test_email_prefixes",
        help=(
            "E-mail prefix treated as test data. May be repeated. "
            f"Defaults to: {', '.join(DEFAULT_TEST_PREFIXES)}"
        ),
    )
    parser.add_argument(
        "--database-url",
        help="Override DATABASE_URL for the cleanup target.",
    )
    parser.add_argument(
        "--upload-directory",
        help="Override CHEMSTUDIO_UPLOAD_DIRECTORY.",
    )
    parser.add_argument(
        "--backup-dir",
        type=Path,
        default=ROOT / "test-results",
        help="Where the pre-change JSON snapshot is written.",
    )
    parser.add_argument(
        "--purge-orphan-vectors",
        action="store_true",
        help=(
            "Also remove Chroma/BM25 chunks whose source checksum no longer "
            "exists in PostgreSQL. Stop the API first: BM25 is cached in "
            "memory by the serving process."
        ),
    )
    args = parser.parse_args()

    prefixes = tuple(
        args.test_email_prefixes or DEFAULT_TEST_PREFIXES
    )
    cutoff = datetime.now(timezone.utc) - timedelta(days=max(0, args.older_than_days))
    database_url = _database_url(args.database_url)
    upload_root = _upload_root(args.upload_directory)
    engine: Engine = create_engine(database_url, pool_pre_ping=True)

    try:
        with engine.connect() as conn:
            stale_users = _stale_users(conn, prefixes, cutoff)
            stale_user_ids = [user["id"] for user in stale_users]
            stale_user_id_set = set(stale_user_ids)
            duplicate_groups = [
                group
                for group in _duplicate_groups(conn)
                if group[0]["user_id"] not in stale_user_id_set
            ]
            stale_documents = _stale_incomplete_documents(
                conn, cutoff, stale_user_ids
            )
            orphan_files = _orphan_files(conn, upload_root, stale_user_ids)
            index_exists = _unique_index_exists(conn)

            print(f"Database: {database_url}")
            print(f"Upload directory: {upload_root}")
            print(f"Test e-mail prefixes: {', '.join(prefixes)}")
            print(f"Age cutoff (days): {args.older_than_days}")
            print()
            print(f"Stale test users: {len(stale_users)}")
            for user in stale_users:
                print(f"  - {user['email']} ({user['id']})")
            print(f"Duplicate document groups: {len(duplicate_groups)}")
            for group in duplicate_groups:
                keeper = max(group, key=_score)
                print(
                    f"  - user={keeper['user_id']} checksum="
                    f"{keeper['checksum_sha256'][:12]}... keep={_score(keeper)}"
                )
                print(f"    {_describe_documents(group)}")
            print(f"Stale incomplete documents: {len(stale_documents)}")
            for document in stale_documents:
                print(
                    f"  - {document['id']} ({document['ingestion_status']}, "
                    f"{document['chunk_count']} chunks, "
                    f"{document['created_at']})"
                )
            print(f"Orphan upload files: {len(orphan_files)}")
            for file in orphan_files:
                print(f"  - {file.relative_to(upload_root).as_posix()}")
            print(f"Live-document unique index present: {index_exists}")
            vector_plan = None
            if args.purge_orphan_vectors:
                remaining_checksums = _remaining_checksums(
                    conn, stale_user_ids
                )
                vector_plan = _plan_orphan_vectors(remaining_checksums)
                print(
                    "Orphan vector chunks: "
                    f"chroma={vector_plan['chroma']}, "
                    f"bm25={vector_plan['bm25']}"
                )
            print()

            if not args.apply:
                print("Dry run only. Re-run with --apply to write changes.")
                return 0

            backup_path = _write_backup(
                args.backup_dir,
                stale_users,
                duplicate_groups,
                stale_documents,
            )
            print(f"Backup snapshot: {backup_path}")

            merged = 0
            with engine.begin() as transaction:
                _delete_users(transaction, stale_user_ids)
                for group in duplicate_groups:
                    keeper = max(group, key=_score)
                    for document in group:
                        if document["id"] == keeper["id"]:
                            continue
                        _merge_documents(
                            transaction, keeper["id"], document["id"]
                        )
                        merged += 1
                _delete_documents(
                    transaction, [row["id"] for row in stale_documents]
                )
                transaction.execute(text(UNIQUE_INDEX_SQL))

            removed_files = 0
            with engine.connect() as conn:
                remaining_orphans = _orphan_files(conn, upload_root, [])
            for file in remaining_orphans:
                try:
                    file.unlink()
                    removed_files += 1
                except OSError as error:
                    print(f"Could not remove {file}: {error}")
            removed_dirs = _remove_empty_directories(upload_root)

            print()
            print(f"Deleted test users: {len(stale_users)}")
            print(f"Merged duplicate documents: {merged}")
            print(f"Deleted stale documents: {len(stale_documents)}")
            print(f"Removed orphan upload files: {removed_files}")
            print(f"Removed empty upload directories: {removed_dirs}")
            if args.purge_orphan_vectors:
                with engine.connect() as conn:
                    remaining_checksums = _remaining_checksums(conn, [])
                vector_result = _purge_orphan_vectors(remaining_checksums)
                print(
                    "Removed orphan vector chunks: "
                    f"chroma={vector_result['chroma']}, "
                    f"bm25={vector_result['bm25']}"
                )
            with engine.connect() as conn:
                print(
                    "Unique index present after apply: "
                    f"{_unique_index_exists(conn)}"
                )
            return 0
    finally:
        engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
