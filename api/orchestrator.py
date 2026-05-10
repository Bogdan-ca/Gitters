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
import os
import time
from datetime import datetime, timedelta, timezone

from api import budget, decisions, load, optimizer, overhead
from api.adapters import all_adapters
from api.agent import _template_explanation, explain
from api.budget import BudgetRefusal
from api.contracts import (
    CandidateSlot,
    CarbonComponents,
    Decision,
    DecisionOverhead,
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


async def _build_candidates(job: JobManifest) -> tuple[list[CandidateSlot], dict[str, float], int]:
    """Build + hydrate candidates. Returns ``(slots, timings_ms, adapter_count)``.

    Timings are split between pure slot enumeration and adapter hydration so
    the overhead trace can attribute time to each pipeline stage separately.
    """
    timings: dict[str, float] = {"build_ms": 0.0, "hydrate_ms": 0.0}
    t0 = time.perf_counter()

    regions = await _allowed_regions(job)
    if not regions:
        timings["build_ms"] = (time.perf_counter() - t0) * 1000.0
        return [], timings, 0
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

    timings["build_ms"] = (time.perf_counter() - t0) * 1000.0

    t1 = time.perf_counter()
    adapters = all_adapters()
    for adapter in adapters:
        try:
            slots = await adapter.hydrate(slots)
        except Exception as exc:
            log.warning("adapter %s failed: %s", adapter.name, exc)
    timings["hydrate_ms"] = (time.perf_counter() - t1) * 1000.0

    return slots, timings, len(adapters)


def _refusal_decision(job: JobManifest, refusal: BudgetRefusal) -> Decision:
    return Decision(
        job_id=job.job_id,
        region=None,
        source_region=job.source_region,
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
    timings: dict[str, float] = {}
    candidates, build_timings, adapter_count = await _build_candidates(job)
    timings.update(build_timings)
    if not candidates:
        raise RuntimeError("no candidate slots could be hydrated")

    candidate_regions = {c.region for c in candidates}
    region_load = await load.utilization_map(candidate_regions)

    t = time.perf_counter()
    best, trace = optimizer.optimize(candidates, job, region_load=region_load)
    timings["optimize_ms"] = (time.perf_counter() - t) * 1000.0

    t = time.perf_counter()
    try:
        status = await budget.check(job, best.total_g)
    except BudgetRefusal as refusal:
        decision = _refusal_decision(job, refusal)
        await decisions.write(decision, job.team, job.mode)
        return decision
    timings["budget_ms"] = (time.perf_counter() - t) * 1000.0

    # The baseline LB strawman doesn't ask an LLM why it picked anything —
    # it just picked. Skip the explanation call to keep the comparison
    # honest, and so the overhead trace correctly attributes 0 LLM cost
    # to the baseline pipeline.
    #
    # Per-job LLM narration is OFF by default to keep API spend down — the
    # simulator fires a job pair every ~10s, so leaving it on burns hundreds
    # of provider calls per hour for prose nobody reads. The bigger insights
    # agent (`/simulation/insights`) still uses the LLM. Set
    # ``GREENSHIFT_LLM_EXPLAIN=1`` to re-enable per-job explanations.
    use_llm = (
        job.mode != "baseline"
        and os.getenv("GREENSHIFT_LLM_EXPLAIN", "0") in {"1", "true", "yes"}
    )
    skip_llm = not use_llm
    if job.mode == "baseline":
        explanation = (
            f"{best.slot.region} selected by carbon-blind {job.scheduler_strategy} "
            f"LB. Total {best.total_g:.0f} gCO2 (scored honestly for comparison)."
        )
        rejected = []
        timings["explain_ms"] = 0.0
    elif use_llm:
        t = time.perf_counter()
        explanation, rejected = await explain(job, best, trace)
        timings["explain_ms"] = (time.perf_counter() - t) * 1000.0
    else:
        # Templated narration — deterministic, zero API cost. Same phrasing
        # the LLM fallback would produce when every provider missed.
        explanation, rejected = _template_explanation(best, trace)
        timings["explain_ms"] = 0.0

    naive_estimate_g = max(r.naive_g for r in trace)
    honest_savings_g = naive_estimate_g - best.total_g

    overhead_payload = overhead.estimate(
        mode=job.mode,
        slots=len(candidates),
        adapters=adapter_count,
        llm_called=not skip_llm,
        timings_ms=timings,
        intensity_g_per_kwh=best.slot.intensity_g_per_kwh or None,
    )

    decision = Decision(
        job_id=job.job_id,
        region=best.slot.region,
        source_region=job.source_region,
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
        overhead=DecisionOverhead.model_validate(overhead_payload),
    )

    # Hand the assignment to the simulated server fleet. If every region was
    # saturated _load_filter still returned the unfiltered minimum, so this
    # call may itself reject — we surface that via the explanation field so
    # the LB simulator can show queue / overload pressure.
    t = time.perf_counter()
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
    timings["write_ms"] = (time.perf_counter() - t) * 1000.0
    return decision
