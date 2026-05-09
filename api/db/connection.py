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
    """Apply schema.sql. Idempotent — uses CREATE TABLE IF NOT EXISTS.

    The lightweight regions-table migration runs *before* the schema script
    so the seed INSERT in schema.sql doesn't fail on an existing DB whose
    regions table predates the new aws_region / azure_region columns.
    """
    schema = SCHEMA_PATH.read_text()
    async with connect() as conn:
        await _migrate_regions_cloud_columns(conn)
        await conn.executescript(schema)
        await _backfill_regions_cloud_columns(conn)
        await conn.commit()


async def _migrate_regions_cloud_columns(conn) -> None:
    """Add aws_region / azure_region columns if the table predates them.

    Safe to run on a fresh DB (the table won't exist yet — the PRAGMA call
    just returns no rows and we skip both ALTERs).
    """
    cur = await conn.execute("PRAGMA table_info(regions)")
    rows = await cur.fetchall()
    if not rows:
        return  # fresh DB; schema.sql will create the table with all columns
    cols = {row["name"] for row in rows}
    if "aws_region" not in cols:
        await conn.execute("ALTER TABLE regions ADD COLUMN aws_region TEXT")
    if "azure_region" not in cols:
        await conn.execute("ALTER TABLE regions ADD COLUMN azure_region TEXT")


async def _backfill_regions_cloud_columns(conn) -> None:
    backfill = [
        ("DE",  "eu-central-1", "germanywestcentral"),
        ("DK1", "eu-north-1",   "swedencentral"),
        ("ES",  "eu-south-2",   "spaincentral"),
        ("RO",  "eu-central-1", "germanywestcentral"),
        ("FR",  "eu-west-3",    "francecentral"),
        ("GB",  "eu-west-2",    "uksouth"),
    ]
    for code, aws, azure in backfill:
        await conn.execute(
            "UPDATE regions SET aws_region = COALESCE(aws_region, ?), "
            "azure_region = COALESCE(azure_region, ?) WHERE code = ?",
            (aws, azure, code),
        )
