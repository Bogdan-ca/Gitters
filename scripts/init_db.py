"""Initialize greenshift.db: apply schema, seed demo team budgets.

Idempotent — safe to re-run. Use ``python scripts/init_db.py`` from repo root.
"""
from __future__ import annotations

import asyncio
import sys
from datetime import date
from pathlib import Path

# Allow running as a script from repo root without installing the package.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from api.db.connection import connect, init_db


def _current_period() -> tuple[str, str]:
    today = date.today()
    period_start = today.replace(day=1)
    if period_start.month == 12:
        period_end = period_start.replace(year=period_start.year + 1, month=1)
    else:
        period_end = period_start.replace(month=period_start.month + 1)
    return period_start.isoformat(), period_end.isoformat()


DEMO_BUDGETS = [
    # Dashboard's `TEAMS` list — these must match dashboard/app.py:33 or
    # the Budget tab 404s on /budgets/{team}.
    ("platform", 10_000_000.0),
    ("research",  5_000_000.0),
    ("data",      3_000_000.0),
    ("ml",        7_500_000.0),
    # Legacy aliases — kept so older scripts / scenarios still resolve.
    ("acme-research", 5_000_000.0),
    ("acme-platform", 10_000_000.0),
]


async def seed_budgets() -> None:
    period_start, period_end = _current_period()
    async with connect() as conn:
        for team, allocated in DEMO_BUDGETS:
            await conn.execute(
                "INSERT OR IGNORE INTO budgets (team, allocated_g, period_start, period_end) "
                "VALUES (?, ?, ?, ?)",
                (team, allocated, period_start, period_end),
            )
        await conn.commit()
    print(f"seeded budgets for period {period_start} -> {period_end}")
    for team, allocated in DEMO_BUDGETS:
        print(f"  {team}: {allocated:,.0f} g")


async def main() -> None:
    await init_db()
    print("schema applied")
    await seed_budgets()


if __name__ == "__main__":
    asyncio.run(main())
