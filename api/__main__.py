"""Windows-safe development launcher for the Chem Process Studio API."""

import asyncio
import os
import sys


if sys.platform == "win32":
    # Set the policy before Uvicorn creates its serving event loop. psycopg's
    # async PostgreSQL driver is not compatible with the default Proactor loop.
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())


if __name__ == "__main__":
    import uvicorn

    config = uvicorn.Config(
        "api.main:app",
        host=os.getenv("CHEMSTUDIO_HOST", "127.0.0.1"),
        port=int(os.getenv("CHEMSTUDIO_PORT", "8000")),
    )
    server = uvicorn.Server(config)

    if sys.platform == "win32":
        with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
            runner.run(server.serve())
    else:
        asyncio.run(server.serve())
