"""Job lifecycle.

For each incoming JobManifest: enumerate (region x hour) candidates,
hydrate via adapters, optimize, check budget, explain, log, return.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from api import budget, decisions, optimizer
from api.adapters import carbon, curtailment
from api.agent import explain
from api.budget import BudgetRefusal
from api.contracts import (
    CandidateSlot,
    CarbonComponents,
    Decision,
    JobManifest,
)
from api.db.connection import connect

_MAX_SLOTS = 48

# Conservative fallbacks when adapters fail; documented as mock numbers so the
# endpoint surface still works without API keys.
_MOCK_INTENSITY = 350.0
_MOCK_FOSSIL = 40.0
_MOCK_CURTAILMENT = 0.0


async def _allowed_regions(job: JobManifest) -> list[tuple[str, str]]:
    async with connect() as conn:
        cur = await conn.execute("SELECT code, emaps_zone FROM regions")
        rows = await cur.fetchall()
    allowed = set(job.allowed_regions)
    return [(r["code"], r["emaps_zone"]) for r in rows if r["code"] in allowed]


async def _hydrate(region: str, zone: str, when: datetime) -> CandidateSlot:
    try:
        latest = await carbon.latest(zone)
        intensity = float(latest.get("carbonIntensity", _MOCK_INTENSITY))
        fossil = float(latest.get("fossilFuelPercentage", _MOCK_FOSSIL))
    except Exception:
        intensity, fossil = _MOCK_INTENSITY, _MOCK_FOSSIL
    try:
        curt = float(await curtailment.curtailed_mwh(zone, when))
    except Exception:
        curt = _MOCK_CURTAILMENT
    return CandidateSlot(
        region=region,
        start_time=when,
        intensity_g_per_kwh=intensity,
        fossil_pct=fossil,
        curtailment_mwh=curt,
    )


async def _build_candidates(job: JobManifest) -> list[CandidateSlot]:
    regions = await _allowed_regions(job)
    if not regions:
        return []
    now = datetime.now(timezone.utc)
    deadline = job.deadline
    if deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=timezone.utc)
    hours = max(1, int((deadline - now).total_seconds() // 3600))
    per_region = max(1, _MAX_SLOTS // len(regions))
    hours = min(hours, per_region)

    slots: list[CandidateSlot] = []
    for region, zone in regions:
        for h in range(hours):
            when = now + timedelta(hours=h)
            slots.append(await _hydrate(region, zone, when))
            if len(slots) >= _MAX_SLOTS:
                return slots
    return slots


def _refusal_decision(job: JobManifest, refusal: BudgetRefusal) -> Decision:
    return Decision(
        job_id=job.job_id,
        region=None,
        start_time=None,
        components=CarbonComponents(
            execution_carbon_g=0.0,
            transfer_carbon_g=0.0,
            coldstart_carbon_g=0.0,
            total_carbon_g=0.0,
        ),
        naive_estimate_g=0.0,
        honest_savings_g=0.0,
        curtailment_active=False,
        budget_remaining_g=refusal.status.remaining_g,
        explanation=refusal.message,
        rejected_alternatives=[],
    )


async def run(job: JobManifest) -> Decision:
    candidates = await _build_candidates(job)
    if not candidates:
        raise RuntimeError("no candidate slots could be hydrated")

    best, trace = optimizer.optimize(candidates, job)

    try:
        status = await budget.check(job, best.total_g)
    except BudgetRefusal as refusal:
        decision = _refusal_decision(job, refusal)
        await decisions.write(decision, job.team, job.mode)
        return decision

    explanation, rejected = await explain(job, best, trace)

    naive_estimate_g = max(r.naive_g for r in trace)
    honest_savings_g = naive_estimate_g - best.total_g

    decision = Decision(
        job_id=job.job_id,
        region=best.slot.region,
        start_time=best.slot.start_time,
        components=CarbonComponents(
            execution_carbon_g=best.execution_g,
            transfer_carbon_g=best.transfer_g,
            coldstart_carbon_g=best.coldstart_g,
            total_carbon_g=best.total_g,
        ),
        naive_estimate_g=naive_estimate_g,
        honest_savings_g=honest_savings_g,
        curtailment_active=best.curtailment_active,
        budget_remaining_g=status.remaining_g - best.total_g,
        explanation=explanation,
        rejected_alternatives=rejected,
    )

    await budget.record(job.team, job.job_id, best.total_g)
    await decisions.write(decision, job.team, job.mode)
    return decision
