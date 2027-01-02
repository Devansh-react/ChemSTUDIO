"""Initialize the database schema, then start the ChemSTUDIO API."""

from __future__ import annotations

import asyncio
import os
import sys

# When executed by filename, Python starts with /app/scripts on sys.path. Add
# the application root explicitly so package imports work in the container.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from database.database import init_db


async def main() -> None:
    await init_db()
    os.execv(sys.executable, [sys.executable, "-m", "api"])


if __name__ == "__main__":
    asyncio.run(main())
