"""TTL key/value cache backed by SQLite.

Wraps every external fetch. ``cached_fetch(key, ttl, fetcher)`` returns from
cache if fresh, otherwise calls ``fetcher()``, stores the result, returns it.
"""
from __future__ import annotations

import json
import time
from typing import Any, Awaitable, Callable

from api.db.connection import connect


async def get(key: str, ttl_seconds: float) -> Any | None:
    async with connect() as conn:
        cur = await conn.execute(
            "SELECT value, stored_at FROM cache WHERE key = ?", (key,)
        )
        row = await cur.fetchone()
        if row is None:
            return None
        if (time.time() - row["stored_at"]) > ttl_seconds:
            return None
        return json.loads(row["value"])


async def set(key: str, value: Any) -> None:
    payload = json.dumps(value, default=str)
    async with connect() as conn:
        await conn.execute(
            "INSERT OR REPLACE INTO cache (key, value, stored_at) VALUES (?, ?, ?)",
            (key, payload, time.time()),
        )
        await conn.commit()


async def cached_fetch(
    key: str,
    ttl_seconds: float,
    fetcher: Callable[[], Awaitable[Any]],
) -> Any:
    cached = await get(key, ttl_seconds)
    if cached is not None:
        return cached
    fresh = await fetcher()
    await set(key, fresh)
    return fresh
