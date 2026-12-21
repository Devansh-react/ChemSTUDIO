r"""Run the retryable document-cleanup worker.

Usage:
    python scripts/run_cleanup_worker.py
    python scripts/run_cleanup_worker.py --once
    python scripts/run_cleanup_worker.py --poll-seconds 5 --batch-size 10

The worker claims jobs atomically in PostgreSQL. It is safe to run this script
alongside API processes that also have CLEANUP_WORKER_ENABLED=true.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from database.database import Database, check_database_health
from services.cleanup_worker import CleanupWorker


async def run(args: argparse.Namespace) -> int:
    db = Database()
    db.initialize()
    try:
        health = await check_database_health(db)
        print(json.dumps({"database": health}, indent=2, default=str))
        if not health.get("available"):
            print("Database prerequisites are not ready.", file=sys.stderr)
            return 2

        worker = CleanupWorker(
            db,
            poll_seconds=args.poll_seconds,
            batch_size=args.batch_size,
        )
        if args.once:
            results = await worker.run_once()
            print(json.dumps(results, indent=2, default=str))
            return 0

        await worker.start()
        print(json.dumps(worker.health(), indent=2, default=str))
        try:
            while worker.running:
                await asyncio.sleep(max(1.0, worker.poll_seconds))
        except (KeyboardInterrupt, asyncio.CancelledError):
            pass
        finally:
            await worker.stop()
            print(json.dumps(worker.health(), indent=2, default=str))
        return 0
    finally:
        await db.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="Process one batch and exit")
    parser.add_argument("--poll-seconds", type=float, default=None)
    parser.add_argument("--batch-size", type=int, default=None)
    args = parser.parse_args()
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
