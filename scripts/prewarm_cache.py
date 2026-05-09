"""Pre-warm the cache before the demo.

Walks the regions table and pulls latest + forecast for each via the carbon
adapter. Cache layer stores results automatically; live demo never hits the
wire.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from api.adapters import carbon
from api.db.connection import connect


async def _regions() -> list[str]:
    async with connect() as conn:
        cur = await conn.execute("SELECT code FROM regions ORDER BY code")
        rows = await cur.fetchall()
    return [r["code"] for r in rows]


async def main() -> None:
    regions = await _regions()
    if not regions:
        print("no regions found — run scripts/init_db.py first")
        return
    for code in regions:
        latest = await carbon.latest(code)
        intensity = latest.get("carbonIntensity") if isinstance(latest, dict) else None
        print(f"latest   {code:4s}  intensity={intensity}")
        forecast = await carbon.forecast(code)
        n = len(forecast) if isinstance(forecast, list) else 0
        print(f"forecast {code:4s}  points={n}")


if __name__ == "__main__":
    asyncio.run(main())
