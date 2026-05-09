"""Job lifecycle.

For each incoming JobManifest:
 1. enumerate (region x hour) candidates up to the deadline
 2. hydrate the whole batch through every adapter in spec §3 order
 3. optimize, check budget, explain, log, return

The orchestrator never knows which adapter produced which field on the
unified ``CandidateSlot`` — that's the whole point of the integration spec.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from api import budget, decisions, load, optimizer
from api.adapters import all_adapters
from api.agent import explain
from api.budget import BudgetRefusal
from api.contracts import (
    CandidateSlot,
    CarbonComponents,
    Decision,
    JobManifest,
)
from api.db.connection import connect

log = logging.getLogger("greenshift.orchestrator")

# 5 regions × 48 hours = 240. Sized for the full prewarm horizon so the
# optimizer can reach negative-price slots that often land tomorrow midday.
_MAX_SLOTS = 240
_MAX_HOURS_PER_REGION = 48


async def _allowed_regions(job: JobManifest) -> list[str]:
    async with connect() as conn:
        cur = await conn.execute("SELECT code FROM regions")
        rows = await cur.fetchall()
    allowed = set(job.allowed_regions)
    return [r["code"] for r in rows if r["code"] in allowed]


async def _build_candidates(job: JobManifest) -> list[CandidateSlot]:
    regions = await _allowed_regions(job)
    if not regions:
        return []
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    deadline = job.deadline
    if deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=timezone.utc)
    hours_remaining = max(1, int((deadline - now).total_seconds() // 3600))
    per_region = max(1, _MAX_SLOTS // len(regions))
    hours = min(hours_remaining, per_region, _MAX_HOURS_PER_REGION)

    slots: list[CandidateSlot] = []
    for region in regions:
        for h in range(hours):
            slots.append(CandidateSlot(region=region, start_time=now + timedelta(hours=h)))
            if len(slots) >= _MAX_SLOTS:
                break
        if len(slots) >= _MAX_SLOTS:
            break

    for adapter in all_adapters():
        try:
            slots = await adapter.hydrate(slots)
        except Exception as exc:
            log.warning("adapter %s failed: %s", adapter.name, exc)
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

    candidate_regions = {c.region for c in candidates}
    region_load = await load.utilization_map(candidate_regions)
    best, trace = optimizer.optimize(candidates, job, region_load=region_load)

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

    # Hand the assignment to the simulated server fleet. If every region was
    # saturated _load_filter still returned the unfiltered minimum, so this
    # call may itself reject — we surface that via the explanation field so
    # the LB simulator can show queue / overload pressure.
    outcome = await load.record_assignment(best.slot.region)
    if outcome.rejected:
        decision_explanation = (
            f"{explanation}  [fleet rejected: {best.slot.region} saturated]"
        )
    elif outcome.failed:
        decision_explanation = (
            f"{explanation}  [fleet error simulated on {best.slot.region}]"
        )
    else:
        decision_explanation = explanation

    decision = decision.model_copy(update={"explanation": decision_explanation})

    await budget.record(job.team, job.job_id, best.total_g)
    await decisions.write(decision, job.team, job.mode)
    return decision
