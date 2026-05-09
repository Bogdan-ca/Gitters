"""SQLite connection helper.

One file holds cache, budgets, decisions, regions. Path comes from
GREENSHIFT_DB env var, defaulting to ``greenshift.db`` in the cwd.
"""
from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path

import aiosqlite

DB_PATH = Path(os.getenv("GREENSHIFT_DB", "greenshift.db"))
SCHEMA_PATH = Path(__file__).with_name("schema.sql")


@asynccontextmanager
async def connect():
    """Yield an aiosqlite connection with row factory set to dicts."""
    conn = await aiosqlite.connect(DB_PATH)
    conn.row_factory = aiosqlite.Row
    try:
        yield conn
    finally:
        await conn.close()


async def init_db() -> None:
    """Apply schema.sql. Idempotent — uses CREATE TABLE IF NOT EXISTS."""
    schema = SCHEMA_PATH.read_text()
    async with connect() as conn:
        await conn.executescript(schema)
        await conn.commit()
