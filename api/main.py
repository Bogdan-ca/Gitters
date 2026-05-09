"""FastAPI gateway.

HTTP surface for GreenShift. Validates inbound JobManifest payloads and
serializes Decision / BudgetStatus responses. No business logic here.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime

from fastapi import FastAPI, HTTPException, Query

from api import budget, decisions, orchestrator
from api.contracts import BudgetStatus, Decision, JobManifest
from api.db.connection import init_db


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    yield


app = FastAPI(title="GreenShift", lifespan=lifespan)


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


# 409 budget refusals are folded into a Decision with region=None by the
# orchestrator, so this handler does not raise on refusal. 503 covers the
# "no slot could be hydrated" failure mode.
@app.post("/jobs", response_model=Decision)
async def submit_job(job: JobManifest) -> Decision:
    try:
        return await orchestrator.run(job)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.get("/budgets/{team}", response_model=BudgetStatus)
async def get_budget(team: str) -> BudgetStatus:
    s = await budget.status(team)
    if s is None:
        raise HTTPException(status_code=404, detail=f"unknown team: {team}")
    return s


@app.get("/decisions", response_model=list[Decision])
async def list_decisions(
    team: str | None = None,
    since: datetime | None = None,
    limit: int = Query(50, ge=1, le=1000),
) -> list[Decision]:
    return await decisions.list_recent(team=team, since=since, limit=limit)
