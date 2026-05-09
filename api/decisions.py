"""Immutable decision log.

Every decision (including refusals) gets a row. Used by the dashboard's
Trace tab and by the benchmark's reporting.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from api.contracts import Decision
from api.db.connection import connect


async def write(decision: Decision, team: str, mode: str) -> None:
    decided_at = datetime.now(timezone.utc).isoformat()
    start_time = decision.start_time.isoformat() if decision.start_time else None
    payload = decision.model_dump_json()
    async with connect() as conn:
        await conn.execute(
            "INSERT OR REPLACE INTO decisions "
            "(job_id, team, decided_at, region, start_time, total_carbon_g, "
            " naive_estimate_g, mode, payload) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                decision.job_id,
                team,
                decided_at,
                decision.region,
                start_time,
                decision.components.total_carbon_g,
                decision.naive_estimate_g,
                mode,
                payload,
            ),
        )
        await conn.commit()


async def list_recent(
    team: str | None = None,
    since: datetime | None = None,
    limit: int = 50,
) -> list[Decision]:
    if since is None:
        since = datetime.now(timezone.utc) - timedelta(hours=24)

    sql = "SELECT payload FROM decisions WHERE decided_at >= ?"
    params: list[object] = [since.isoformat()]
    if team is not None:
        sql += " AND team = ?"
        params.append(team)
    sql += " ORDER BY decided_at DESC LIMIT ?"
    params.append(limit)

    async with connect() as conn:
        cur = await conn.execute(sql, tuple(params))
        rows = await cur.fetchall()

    return [Decision.model_validate_json(row["payload"]) for row in rows]
