"""Read-only sandbox for the planning agent.

The /agent/plan endpoint lets an LLM propose schedules for a batch of jobs.
This module exposes the world it gets to see: hydrated candidate slots, a
scoring function, and a "what would the optimizer do" oracle.

Critical invariants (enforced here, not in the LLM prompt):

  1. No writes. No budget ledger touch, no decisions row, no load fleet
     dispatch. Anything in this file is a pure function over an in-memory
     ``SandboxWorld``. The agent path therefore has zero production effect.
  2. Same scorer as production. ``score_plan`` runs every assignment
     through ``optimizer.score_slot`` — the same function ``orchestrator.run``
     uses. The agent cannot claim savings the optimizer's own math doesn't
     agree with.
  3. Same hydrated slots for both lanes. The harness builds one world and
     feeds it to both the optimizer (per job) and the agent (over the
     batch). Differences in the result come from the planner, not from
     diverging input data.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from api import optimizer
from api.adapters import all_adapters
from api.contracts import CandidateResult, CandidateSlot, JobManifest
from api.db.connection import connect

log = logging.getLogger("greenshift.sandbox")

_MAX_HOURS_PER_REGION = 48
_MAX_TOTAL_SLOTS = 480  # 10 regions * 48h headroom; bigger than orchestrator's
                        # 240 because the agent plans across multiple jobs


# --- world ------------------------------------------------------------------


@dataclass
class SandboxWorld:
    """Hydrated state every tool reads from.

    ``slots_by_key`` maps ``(region, ISO start_time)`` to the hydrated slot
    so ``score_plan`` can resolve the agent's assignments without re-scanning.
    """

    jobs: list[JobManifest]
    slots: list[CandidateSlot]
    slots_by_key: dict[tuple[str, str], CandidateSlot]
    now_floor: datetime
    max_deadline: datetime
    hydrate_ms: float
    adapter_count: int

    def slots_for_region(self, region: str) -> list[CandidateSlot]:
        return [s for s in self.slots if s.region == region]


# --- world construction -----------------------------------------------------


async def _allowed_zones(jobs: list[JobManifest]) -> list[str]:
    """Intersect each job's allowed regions with what's seeded in the DB."""
    async with connect() as conn:
        cur = await conn.execute("SELECT code FROM regions")
        rows = await cur.fetchall()
    seeded = {r["code"] for r in rows}
    union: set[str] = set()
    for j in jobs:
        union.update(j.allowed_regions)
    return sorted(seeded & union)


def _job_max_deadline(jobs: list[JobManifest]) -> datetime:
    deadlines: list[datetime] = []
    for j in jobs:
        d = j.deadline
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        deadlines.append(d)
    return max(deadlines)


async def build_world(jobs: list[JobManifest]) -> SandboxWorld:
    """Build a hydrated world the agent can plan over.

    One hydration pass for the whole batch — the candidate set is the union
    of every job's allowed regions, capped at ``_MAX_HOURS_PER_REGION`` per
    region and ``_MAX_TOTAL_SLOTS`` overall. Smaller than what
    ``orchestrator._build_candidates`` does because we need the agent to
    iterate across this in tool calls without blowing the prompt budget.
    """
    if not jobs:
        raise ValueError("build_world requires at least one job")

    regions = await _allowed_zones(jobs)
    if not regions:
        raise RuntimeError("no candidate regions: jobs' allowed_regions don't match seeded regions")

    now_floor = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    max_deadline = _job_max_deadline(jobs)
    horizon_hours = max(1, int((max_deadline - now_floor).total_seconds() // 3600))
    per_region = max(1, _MAX_TOTAL_SLOTS // len(regions))
    hours = min(horizon_hours, per_region, _MAX_HOURS_PER_REGION)

    slots: list[CandidateSlot] = []
    for region in regions:
        for h in range(hours):
            slots.append(CandidateSlot(region=region, start_time=now_floor + timedelta(hours=h)))
            if len(slots) >= _MAX_TOTAL_SLOTS:
                break
        if len(slots) >= _MAX_TOTAL_SLOTS:
            break

    t0 = time.perf_counter()
    adapters = all_adapters()
    for adapter in adapters:
        try:
            slots = await adapter.hydrate(slots)
        except Exception as exc:  # noqa: BLE001
            log.warning("sandbox adapter %s failed: %s", adapter.name, exc)
    hydrate_ms = (time.perf_counter() - t0) * 1000.0

    by_key = {(s.region, s.start_time.isoformat()): s for s in slots}
    return SandboxWorld(
        jobs=jobs,
        slots=slots,
        slots_by_key=by_key,
        now_floor=now_floor,
        max_deadline=max_deadline,
        hydrate_ms=hydrate_ms,
        adapter_count=len(adapters),
    )


# --- tool: list_zones -------------------------------------------------------


def list_zones(world: SandboxWorld) -> list[str]:
    """Distinct regions present in the hydrated world."""
    return sorted({s.region for s in world.slots})


# --- tool: get_forecast -----------------------------------------------------


_FORECAST_FIELDS_PER_SLOT = (
    "intensity_g_per_kwh",
    "fossil_pct",
    "wind_mw",
    "solar_mw",
    "total_generation_mw",
    "day_ahead_price_eur_per_mwh",
    "is_negative_price",
    "is_low_price",
    "curtailment_mwh",
)


def _slot_forecast_dict(s: CandidateSlot) -> dict[str, Any]:
    out = {
        "region": s.region,
        "start_time": s.start_time.isoformat(),
    }
    for f in _FORECAST_FIELDS_PER_SLOT:
        v = getattr(s, f, None)
        if isinstance(v, float):
            out[f] = round(v, 3)
        else:
            out[f] = v
    return out


def get_forecast(world: SandboxWorld, zone: str, hours: int = 24) -> dict[str, Any]:
    """Return ``hours`` of hydrated state for one zone.

    Trimmed to the fields the planner actually needs to choose between
    slots — hides sustainability / weather / GPU pricing fields, which are
    not load-bearing for the carbon-minimization objective.
    """
    if not isinstance(zone, str) or not zone:
        return {"error": "zone must be a non-empty string"}
    hours = max(1, min(int(hours), _MAX_HOURS_PER_REGION))
    matches = [s for s in world.slots if s.region == zone][:hours]
    if not matches:
        return {"error": f"no slots hydrated for zone {zone!r}", "zone": zone, "available": list_zones(world)}
    return {
        "zone": zone,
        "hours": len(matches),
        "slots": [_slot_forecast_dict(s) for s in matches],
    }


# --- tool: score_plan -------------------------------------------------------


def _job_lookup(jobs: list[JobManifest]) -> dict[str, JobManifest]:
    return {j.job_id: j for j in jobs}


def _resolve_assignment(
    world: SandboxWorld,
    job: JobManifest,
    region: str,
    start_time_iso: str,
) -> tuple[CandidateSlot | None, str]:
    """Find the hydrated slot the agent picked, or return an error string.

    Two error modes the LLM commonly hits:
      - ``region`` not in ``job.allowed_regions`` — the harness still accepts
        this for honest scoring, but flags it so the user sees the rule break.
      - ``start_time`` doesn't match any hydrated slot — typo in the ISO
        string, or the agent invented a time outside the horizon.
    """
    if region not in job.allowed_regions:
        return None, f"region {region!r} not in job.allowed_regions {job.allowed_regions}"
    slot = world.slots_by_key.get((region, start_time_iso))
    if slot is None:
        # Tolerate slight ISO format drift (e.g. "+00:00" vs "Z") by parsing.
        try:
            dt = datetime.fromisoformat(start_time_iso.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            slot = world.slots_by_key.get((region, dt.isoformat()))
        except (ValueError, AttributeError):
            slot = None
    if slot is None:
        return None, f"no hydrated slot for ({region}, {start_time_iso})"
    deadline = job.deadline if job.deadline.tzinfo else job.deadline.replace(tzinfo=timezone.utc)
    if slot.start_time > deadline:
        return None, f"start_time {start_time_iso} is after job deadline {deadline.isoformat()}"
    return slot, ""


def score_plan(
    world: SandboxWorld,
    assignments: list[dict[str, Any]],
) -> dict[str, Any]:
    """Score a proposed plan with the production scorer.

    Each entry in ``assignments`` must be ``{job_id, region, start_time}``.
    Unassigned jobs (in ``world.jobs`` but not in ``assignments``) are
    listed in ``unassigned`` so the agent can see what it forgot.
    """
    if not isinstance(assignments, list):
        return {"error": "assignments must be a list of {job_id, region, start_time}"}

    jobs_by_id = _job_lookup(world.jobs)
    seen: set[str] = set()
    per_job: list[dict[str, Any]] = []
    total_g = 0.0
    total_naive_g = 0.0
    errors: list[str] = []

    for entry in assignments:
        if not isinstance(entry, dict):
            errors.append(f"assignment entry is not an object: {entry!r}")
            continue
        job_id = entry.get("job_id")
        region = entry.get("region")
        start_time = entry.get("start_time")
        if not (isinstance(job_id, str) and isinstance(region, str) and isinstance(start_time, str)):
            errors.append(f"assignment requires string job_id, region, start_time — got {entry!r}")
            continue
        if job_id in seen:
            errors.append(f"job_id {job_id!r} appears twice")
            continue
        seen.add(job_id)
        job = jobs_by_id.get(job_id)
        if job is None:
            errors.append(f"unknown job_id {job_id!r}")
            continue
        slot, err = _resolve_assignment(world, job, region, start_time)
        if slot is None:
            per_job.append({
                "job_id": job_id,
                "region": region,
                "start_time": start_time,
                "error": err,
            })
            continue
        # Score with the same function the production optimizer uses.
        # ``mode`` on the manifest controls naive vs. honest accounting; the
        # agent's payload sets ``mode="honest"`` by default, which is the
        # comparison we care about.
        result = optimizer.score_slot(slot, job)
        total_g += result.total_g
        total_naive_g += result.naive_g
        per_job.append({
            "job_id": job_id,
            "region": region,
            "start_time": slot.start_time.isoformat(),
            "execution_g": round(result.execution_g, 1),
            "transfer_g": round(result.transfer_g, 1),
            "coldstart_g": round(result.coldstart_g, 1),
            "total_g": round(result.total_g, 1),
            "naive_g": round(result.naive_g, 1),
        })

    unassigned = [j.job_id for j in world.jobs if j.job_id not in seen]

    return {
        "total_g": round(total_g, 1),
        "naive_total_g": round(total_naive_g, 1),
        "per_job": per_job,
        "unassigned": unassigned,
        "errors": errors,
    }


# --- tool: what_would_optimizer_do ------------------------------------------


def what_would_optimizer_do(world: SandboxWorld, job: JobManifest) -> dict[str, Any]:
    """Run the deterministic optimizer for one job and return its choice.

    Useful for the agent as a baseline reference: "the optimizer would pick
    X with cost Y; can I beat that across the batch?". Hands back a JSON
    payload, not a dataclass, so it drops straight into the conversation.
    """
    candidates = [s for s in world.slots if s.region in set(job.allowed_regions)]
    if not candidates:
        return {"error": "no candidates in job.allowed_regions"}
    best, _trace = optimizer.optimize(candidates, job, region_load=None)
    return {
        "job_id": job.job_id,
        "region": best.slot.region,
        "start_time": best.slot.start_time.isoformat(),
        "execution_g": round(best.execution_g, 1),
        "transfer_g": round(best.transfer_g, 1),
        "coldstart_g": round(best.coldstart_g, 1),
        "total_g": round(best.total_g, 1),
        "naive_g": round(best.naive_g, 1),
    }


# --- aggregate: run optimizer over the full batch ---------------------------


def optimizer_plan(world: SandboxWorld) -> dict[str, Any]:
    """The deterministic baseline the harness compares the agent against.

    Runs the optimizer for every job and aggregates *raw* totals, then
    rounds for display. Summing pre-rounded per-job values asymmetric to
    ``score_plan`` (which accumulates raw and rounds once) produces phantom
    sub-gram "wins" — keep both paths arithmetic-equivalent.
    """
    per_job: list[dict[str, Any]] = []
    total_g = 0.0
    total_naive_g = 0.0
    for job in world.jobs:
        candidates = [s for s in world.slots if s.region in set(job.allowed_regions)]
        if not candidates:
            per_job.append({"job_id": job.job_id, "error": "no candidates in job.allowed_regions"})
            continue
        best, _trace = optimizer.optimize(candidates, job, region_load=None)
        total_g += best.total_g
        total_naive_g += best.naive_g
        per_job.append({
            "job_id": job.job_id,
            "region": best.slot.region,
            "start_time": best.slot.start_time.isoformat(),
            "execution_g": round(best.execution_g, 1),
            "transfer_g": round(best.transfer_g, 1),
            "coldstart_g": round(best.coldstart_g, 1),
            "total_g": round(best.total_g, 1),
            "naive_g": round(best.naive_g, 1),
        })
    return {
        "total_g": round(total_g, 1),
        "naive_total_g": round(total_naive_g, 1),
        "per_job": per_job,
        "unassigned": [],
        "errors": [],
    }
