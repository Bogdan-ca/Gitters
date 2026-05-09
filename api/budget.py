"""Budget service.

Three states:
  < 85%        -> approve
  85% – 100%   -> approve only if priority == "high"
  > 100%       -> refuse non-high-priority work outright
"""
from __future__ import annotations

from datetime import datetime, timezone

from api.contracts import BudgetStatus, JobManifest
from api.db.connection import connect


class BudgetRefusal(Exception):
    """Raised by ``check`` when the request must be refused."""

    def __init__(self, message: str, status: BudgetStatus):
        super().__init__(message)
        self.message = message
        self.status = status


async def status(team: str) -> BudgetStatus | None:
    async with connect() as conn:
        cur = await conn.execute(
            "SELECT allocated_g FROM budgets WHERE team = ?", (team,)
        )
        row = await cur.fetchone()
        if row is None:
            return None
        allocated = float(row["allocated_g"])

        cur = await conn.execute(
            "SELECT COALESCE(SUM(consumed_g), 0) AS s FROM budget_ledger WHERE team = ?",
            (team,),
        )
        consumed = float((await cur.fetchone())["s"])

    remaining = allocated - consumed
    overrun_pct = max(0.0, ((consumed - allocated) / allocated) * 100.0) if allocated else 0.0
    return BudgetStatus(
        team=team,
        allocated_g=allocated,
        consumed_g=consumed,
        remaining_g=remaining,
        projected_overrun_pct=overrun_pct,
    )


async def check(job: JobManifest, projected_g: float) -> BudgetStatus:
    """Validate the projected cost against the team's budget.

    Returns the post-check status on approval, or raises BudgetRefusal.
    Does NOT debit; that happens in ``record`` once the decision is committed.
    """
    s = await status(job.team)
    if s is None:
        raise BudgetRefusal(f"unknown team: {job.team}", BudgetStatus(
            team=job.team, allocated_g=0, consumed_g=0,
            remaining_g=0, projected_overrun_pct=0,
        ))

    projected_consumed = s.consumed_g + projected_g
    pct = (projected_consumed / s.allocated_g) if s.allocated_g else 1.0

    if pct > 1.0 and job.priority != "high":
        raise BudgetRefusal(
            "Team budget exceeded. Defer this job or reduce its scope.", s
        )
    if pct >= 0.85 and job.priority != "high":
        raise BudgetRefusal(
            "Approaching budget limit. Only high-priority jobs admitted; "
            "consider deferring or downgrading compute.",
            s,
        )
    return s


async def record(team: str, job_id: str, consumed_g: float) -> None:
    async with connect() as conn:
        await conn.execute(
            "INSERT INTO budget_ledger (team, job_id, consumed_g, at) VALUES (?, ?, ?, ?)",
            (team, job_id, consumed_g, datetime.now(timezone.utc).isoformat()),
        )
        await conn.commit()
