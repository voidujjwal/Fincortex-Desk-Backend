"""Run Supabase queries without blocking the event loop.

supabase-py's client is synchronous. Calling `.execute()` inside an async
route blocks every other request until the HTTP round trip finishes, so
queries are run on a worker thread instead.
"""

import asyncio
from typing import Any


async def run_query(builder: Any) -> Any:
    """Execute a PostgREST query builder on a worker thread."""
    return await asyncio.to_thread(builder.execute)
