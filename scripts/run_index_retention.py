"""Report and safely remove obsolete index versions.

Dry run (default) prints the required pre-deletion report:

    python scripts/run_index_retention.py --user-id <uuid>

Apply after reviewing the report:

    python scripts/run_index_retention.py --user-id <uuid> --apply --yes

Active versions, rebuilding documents, and pending/repair manifests are never
selected. Deletion is batched, transactional per version, audited, and safe to
rerun.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from database.database import Database  # noqa: E402
from services.index_retention_service import IndexRetentionService  # noqa: E402


async def run(args: argparse.Namespace) -> int:
    db = Database()
    db.initialize()
    try:
        service = IndexRetentionService(db)
        user_id = UUID(args.user_id) if args.user_id else None
        document_id = UUID(args.document_id) if args.document_id else None
        if args.apply:
            if not args.yes:
                print(
                    "Refusing to delete without --yes after reviewing the report.",
                    file=sys.stderr,
                )
                return 2
            result = await service.apply(
                user_id=user_id,
                document_id=document_id,
                min_age_days=args.min_age_days,
                keep_versions=args.keep_versions,
                batch_size=args.batch_size,
                max_batches=args.max_batches,
                confirm=True,
            )
        else:
            result = await service.plan(
                user_id=user_id,
                document_id=document_id,
                min_age_days=args.min_age_days,
                keep_versions=args.keep_versions,
                limit=args.batch_size,
            )
        print(json.dumps(result, indent=2, default=str))
        return 0
    finally:
        await db.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--user-id", default=None)
    parser.add_argument("--document-id", default=None)
    parser.add_argument("--min-age-days", type=int, default=None)
    parser.add_argument("--keep-versions", type=int, default=None)
    parser.add_argument("--batch-size", type=int, default=None)
    parser.add_argument("--max-batches", type=int, default=10)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--yes", action="store_true")
    args = parser.parse_args()
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
