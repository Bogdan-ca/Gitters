"""FastAPI gateway.

HTTP surface for GreenShift. Validates inbound JobManifest payloads and
serializes Decision / BudgetStatus responses. No business logic here.
"""
from __future__ import annotations

import os
from contextlib import asynccontextmanager
from datetime import datetime

from fastapi import FastAPI, HTTPException, Query

from api import (
    budget,
    decisions,
    insights,
    live,
    load,
    orchestrator,
    simulator,
    sustainability,
)
from api.contracts import (
    BudgetStatus,
    Decision,
    JobManifest,
    LiveRegionState,
    LiveSnapshot,
    SustainabilityRegionState,
    SustainabilitySnapshot,
)
from api.db.connection import connect, init_db


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    async with connect() as conn:
        cur = await conn.execute("SELECT code FROM regions")
        rows = await cur.fetchall()
    await load.configure([r["code"] for r in rows])

    # Auto-start the simulator unless explicitly disabled. Lets the
    # dashboard show data the moment the page loads.
    if os.getenv("GREENSHIFT_AUTO_SIMULATE", "1") not in {"0", "false", "no"}:
        try:
            interval = float(os.getenv("GREENSHIFT_SIM_INTERVAL_S", "10"))
        except ValueError:
            interval = 10.0
        await simulator.start(interval_s=interval)

    try:
        yield
    finally:
        await simulator.stop()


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


@app.get("/load")
async def get_load() -> dict:
    """Per-region utilization snapshot — drives the LB simulator dashboard."""
    snap = await load.snapshot()
    regions = [s.as_dict() for s in snap]
    total_active = sum(s.active for s in snap)
    total_capacity = sum(s.capacity for s in snap)
    return {
        "regions": regions,
        "total_active": total_active,
        "total_capacity": total_capacity,
        "fleet_utilization": (total_active / total_capacity) if total_capacity else 0.0,
    }


# Live energy-map snapshot. Hydrates one slot per region for the current
# floor-hour through every adapter, then returns the populated state. A 60s
# in-memory cache absorbs dashboard polling; per-adapter SQLite caches
# absorb longer horizons. Map renderers can plot ``lat`` / ``lng`` directly.
@app.get("/live", response_model=LiveSnapshot)
async def live_snapshot() -> LiveSnapshot:
    return await live.snapshot()


@app.get("/live/{region}", response_model=LiveRegionState)
async def live_region(region: str) -> LiveRegionState:
    state = await live.snapshot_one(region)
    if state is None:
        raise HTTPException(status_code=404, detail=f"unknown region: {region}")
    return state


# Per-region sustainability projection — water, carbon, electricity, embodied,
# e-waste, air quality, community, regulatory + operator badges. Aggregates
# ~40 government, agency, NGO, and operator data sources via the same adapter
# pipeline that powers /live.
@app.get("/sustainability", response_model=SustainabilitySnapshot)
async def sustainability_snapshot() -> SustainabilitySnapshot:
    return await sustainability.snapshot()


@app.get("/sustainability/{region}", response_model=SustainabilityRegionState)
async def sustainability_region(region: str) -> SustainabilityRegionState:
    state = await sustainability.snapshot_one(region)
    if state is None:
        raise HTTPException(status_code=404, detail=f"unknown region: {region}")
    return state


# ---------------------------------------------------------------------------
# Simulation endpoints — drive the side-by-side baseline vs GreenShift demo.
# The simulator runs both schedulers on the same synthesized jobs so the
# dashboard can render two cumulative-carbon timelines diverging in real
# time. /simulation/insights also runs the LLM agent over recent pairs.
# ---------------------------------------------------------------------------


@app.get("/simulation/state")
async def simulation_state() -> dict:
    return simulator.state()


@app.post("/simulation/start")
async def simulation_start(interval_s: float | None = None) -> dict:
    return await simulator.start(interval_s=interval_s)


@app.post("/simulation/stop")
async def simulation_stop() -> dict:
    return await simulator.stop()


@app.get("/simulation/pairs")
async def simulation_pairs(
    hours: int = Query(6, ge=1, le=72),
    limit: int = Query(50, ge=1, le=500),
) -> dict:
    """Aggregates + paired decisions, no LLM call (fast for live polling)."""
    return await insights.pairs_only(hours=hours, limit=limit)


@app.get("/simulation/insights")
async def simulation_insights(hours: int = Query(6, ge=1, le=72)) -> dict:
    """Full insights snapshot including the LLM-generated narration."""
    return await insights.snapshot(hours=hours)
