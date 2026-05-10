"""FastAPI gateway.

HTTP surface for GreenShift. Validates inbound JobManifest payloads and
serializes Decision / BudgetStatus responses. No business logic here.
"""
from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from datetime import datetime

# Adapter loggers default to WARNING — every silent-skip-on-failure prints a
# warning per region per pair. On HF Spaces this floods the build/run logs
# (climate_trace 404, open-meteo 429, ember CSV-as-HTML, …). The adapters
# always silent-skip, so the warnings are not actionable at runtime —
# bump them to ERROR by default, opt back in via env if debugging.
_adapter_log_level = os.getenv("GREENSHIFT_ADAPTER_LOG_LEVEL", "ERROR").upper()
logging.getLogger("greenshift.adapter").setLevel(_adapter_log_level)

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, Field

from api import (
    agent_planner,
    budget,
    decisions,
    insights,
    live,
    load,
    orchestrator,
    sandbox,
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


# ---------------------------------------------------------------------------
# Agent planner — sandboxed, no production effect.
#
# Hands a batch of jobs to an LLM with read-only tools (list_zones, forecast,
# what_would_optimizer_do, score_plan) and asks it to propose a placement.
# The agent's plan is then re-scored with the same ``optimizer.score_slot``
# the production path uses, so the optimizer-vs-agent comparison is honest:
# both lanes see the same hydrated candidates, both use the same scorer,
# only the policy differs. Nothing here writes to the decisions log, the
# budget ledger, or the load fleet — the endpoint is for evaluation only.
# ---------------------------------------------------------------------------


class AgentPlanRequest(BaseModel):
    jobs: list[JobManifest] = Field(..., min_length=1, max_length=20)


class AgentPlanLane(BaseModel):
    total_g: float
    naive_total_g: float
    per_job: list[dict]
    unassigned: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)


class AgentLaneMeta(AgentPlanLane):
    status: str
    iterations: int
    provider: str | None = None
    rationale: str = ""


class AgentPlanResponse(BaseModel):
    world: dict
    optimizer: AgentPlanLane
    agent: AgentLaneMeta
    comparison: dict
    tool_calls: list[dict] | None = None


@app.post("/agent/plan", response_model=AgentPlanResponse)
async def agent_plan(
    request: AgentPlanRequest,
    include_trace: bool = Query(False, description="Include the agent's full tool-call transcript."),
) -> AgentPlanResponse:
    try:
        world = await sandbox.build_world(request.jobs)
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=503, detail=str(exc))

    optimizer_lane = sandbox.optimizer_plan(world)
    agent_run = await agent_planner.plan(world)
    agent_score = sandbox.score_plan(world, agent_run["assignments"])

    opt_total = optimizer_lane["total_g"]
    agent_total = agent_score["total_g"]
    # Only attribute savings if the agent assigned every job AND every entry
    # scored cleanly. Partial plans (unassigned), validation errors, and
    # per-job deadline / region / unknown-slot errors all disqualify the
    # comparison — otherwise an agent could "win" by intentionally producing
    # malformed entries that score 0 g.
    per_job_errors = [e for e in agent_score["per_job"] if e.get("error")]
    fully_assigned = (
        not agent_score["unassigned"]
        and not agent_score["errors"]
        and not per_job_errors
    )
    if fully_assigned and opt_total > 0:
        savings_g = opt_total - agent_total
        savings_pct = (savings_g / opt_total) * 100.0
    else:
        savings_g = 0.0
        savings_pct = 0.0

    if not fully_assigned:
        if per_job_errors:
            disqualifier = f"per-job errors: {len(per_job_errors)}"
        elif agent_score["unassigned"]:
            disqualifier = f"unassigned jobs: {len(agent_score['unassigned'])}"
        elif agent_score["errors"]:
            disqualifier = f"validation errors: {len(agent_score['errors'])}"
        else:
            disqualifier = "incomplete plan"
    else:
        disqualifier = ""

    comparison = {
        "fully_assigned": fully_assigned,
        "disqualifier": disqualifier,
        "savings_g": round(savings_g, 1),
        "savings_pct": round(savings_pct, 2),
        "winner": (
            "agent" if fully_assigned and savings_g > 0
            else "optimizer" if fully_assigned and savings_g < 0
            else "tie" if fully_assigned
            else f"optimizer ({disqualifier})"
        ),
    }

    return AgentPlanResponse(
        world={
            "regions": sandbox.list_zones(world),
            "slots": len(world.slots),
            "hydrate_ms": round(world.hydrate_ms, 1),
            "adapter_count": world.adapter_count,
            "now_floor": world.now_floor.isoformat(),
            "max_deadline": world.max_deadline.isoformat(),
        },
        optimizer=AgentPlanLane(**optimizer_lane),
        agent=AgentLaneMeta(
            status=agent_run["status"],
            iterations=agent_run["iterations"],
            provider=agent_run["provider"],
            rationale=agent_run["rationale"],
            **agent_score,
        ),
        comparison=comparison,
        tool_calls=agent_run["tool_calls"] if include_trace else None,
    )
