"""Deterministic optimizer.

Given a hydrated list of candidate slots and a job, pick the best slot and
produce the full trace. Pure function, no I/O. Same inputs -> same output.

The LLM never enters this module.

Modes (integration spec §6):
    naive             — minimize naive grid-average estimate (legacy strawman)
    honest            — apply marginal estimator + curtailment heuristic
    curtailment_only  — only consider slots with high renewable share
    negative_price    — only consider slots where the day-ahead market clears
                        below zero. Treats execution carbon as zero in those
                        slots: generators are paying consumers to take the
                        kWh, so no one else was bidding on it.
    baseline          — carbon-blind LB strawman. Delegates slot selection
                        to ``api.baseline`` (source-pin / round-robin /
                        least-loaded / random) and scores the pick with the
                        same honest carbon model used by ``honest``, so
                        side-by-side savings comparisons are apples-to-apples.
"""
from __future__ import annotations

from api.contracts import (
    CandidateResult,
    CandidateSlot,
    JobManifest,
)

# Constants — documented on the trade-offs slide.
NETWORK_KWH_PER_GB = 0.06           # Aslan et al. 2018
COLD_START_KWH = 0.01               # fixed assumption
GAS_MARGINAL_GCO2_PER_KWH = 490.0   # IEA gas-on-margin proxy
FOSSIL_PCT_THRESHOLD = 20.0         # fossil_pct above this -> use gas marginal

# Renewable-share heuristic for the soft curtailment discount used in honest mode.
RENEWABLE_HEURISTIC_FOSSIL_MAX = 20.0
RENEWABLE_HEURISTIC_SHARE = 0.5      # wind+solar > 50% of total generation
RENEWABLE_DISCOUNT = 0.3             # discounted execution carbon, not zero

# Hard-filter thresholds for curtailment_only mode.
CURTAILMENT_ONLY_FOSSIL_MAX = 25.0

# Soft load-spreading bias (used only for ranking, never altering reported
# carbon). When two slots have similar carbon, prefer the less-loaded region
# so the simulated server fleet doesn't all stampede into one zone.
LOAD_PENALTY_MAX = 0.40  # at 100% utilization, score is multiplied by 1.40


def marginal_intensity(grid_average: float, fossil_pct: float) -> float:
    """Marginal estimator. Documented as an upper bound, not precise."""
    if fossil_pct > FOSSIL_PCT_THRESHOLD:
        return GAS_MARGINAL_GCO2_PER_KWH
    return grid_average


def _has_high_renewable_share(slot: CandidateSlot) -> bool:
    """True iff generation-mix data is present AND wind+solar > 50% of total."""
    if slot.total_generation_mw <= 0:
        return False
    return (slot.wind_mw + slot.solar_mw) > RENEWABLE_HEURISTIC_SHARE * slot.total_generation_mw


def _filter_passes(slot: CandidateSlot, mode: str) -> bool:
    """Hard filter — return False to disqualify this slot for the chosen mode."""
    if mode == "negative_price":
        return slot.is_negative_price
    if mode == "curtailment_only":
        # Old curtailment heuristic + the new mix-aware one — either qualifies.
        if slot.curtailment_mwh > 0:
            return True
        if slot.fossil_pct >= CURTAILMENT_ONLY_FOSSIL_MAX:
            return False
        return (slot.wind_mw + slot.solar_mw) > 0
    return True


def score_slot(slot: CandidateSlot, job: JobManifest) -> CandidateResult:
    """Compute the four cost components for one candidate slot.

    Naive mode is intentionally honest about its strawman: it uses the raw
    grid average with no marginal correction and no transfer / cold-start
    overhead. It exists so the waterfall has a baseline to subtract from.
    """
    if job.mode == "naive":
        execution_g = job.estimated_kwh * slot.intensity_g_per_kwh
        return CandidateResult(
            slot=slot,
            execution_g=execution_g,
            transfer_g=0.0,
            coldstart_g=0.0,
            total_g=execution_g,
            naive_g=execution_g,
            curtailment_active=slot.curtailment_mwh > 0,
            negative_price_active=slot.is_negative_price,
        )

    intensity = marginal_intensity(slot.intensity_g_per_kwh, slot.fossil_pct)
    naive_g = job.estimated_kwh * slot.intensity_g_per_kwh

    # Carbon attribution for the kWh actually consumed.
    if slot.is_negative_price:
        # Generators are paying consumers to take it; no displacement effect.
        execution_g = 0.0
    elif _has_high_renewable_share(slot):
        # Soft curtailment discount — the kWh is mostly clean but we don't
        # claim zero, only a 70% reduction. Documented on the slide.
        execution_g = RENEWABLE_DISCOUNT * job.estimated_kwh * intensity
    else:
        execution_g = job.estimated_kwh * intensity

    same_region = slot.region == job.source_region
    transfer_g = 0.0 if same_region else job.data_size_gb * NETWORK_KWH_PER_GB * intensity
    coldstart_g = 0.0 if same_region else COLD_START_KWH * intensity

    total_g = execution_g + transfer_g + coldstart_g
    return CandidateResult(
        slot=slot,
        execution_g=execution_g,
        transfer_g=transfer_g,
        coldstart_g=coldstart_g,
        total_g=total_g,
        naive_g=naive_g,
        curtailment_active=slot.curtailment_mwh > 0 or _has_high_renewable_share(slot),
        negative_price_active=slot.is_negative_price,
    )


def _load_adjusted_score(result: CandidateResult, region_load: dict[str, float] | None) -> float:
    """Score used for *ranking only* — keeps ``result.total_g`` untouched.

    Below 100% utilization, applies a soft penalty proportional to load.
    At/above 100% the slot is dropped by ``_load_filter`` instead, so this
    function never sees a saturated region in normal operation.
    """
    if not region_load:
        return result.total_g
    util = region_load.get(result.slot.region, 0.0)
    util = max(0.0, min(1.0, util))
    return result.total_g * (1.0 + LOAD_PENALTY_MAX * util)


def _load_filter(
    results: list[CandidateResult],
    region_load: dict[str, float] | None,
) -> list[CandidateResult]:
    """Drop slots whose region is fully saturated (utilization >= 1.0).

    Real load balancers don't dispatch to a server already at capacity —
    that would just queue or drop. If *every* region is saturated we fall
    back to the full set so the optimizer still picks something (the LB
    will then likely report a rejection, which the simulator surfaces).
    """
    if not region_load:
        return results
    available = [
        r for r in results
        if region_load.get(r.slot.region, 0.0) < 1.0
    ]
    return available or results


def optimize(
    candidates: list[CandidateSlot],
    job: JobManifest,
    region_load: dict[str, float] | None = None,
) -> tuple[CandidateResult, list[CandidateResult]]:
    """Score every candidate; return ``(best, full_trace)``.

    Selection rule by mode:
      - ``naive``                  -> minimize ``naive_g``
      - ``honest``                 -> minimize ``total_g``
      - ``curtailment_only``       -> minimize ``total_g`` among renewable-rich slots
      - ``negative_price``         -> minimize ``total_g`` among negative-price slots

    Filtered modes fall back to the global minimum if no slot passes the
    filter, so the optimizer never returns ``None``. The trace marks which
    slots were filtered out via the ``CandidateResult`` fields.

    ``region_load`` is an optional ``{region: utilization 0..1}`` map. Used
    twice: a hard filter on saturated regions (utilization >= 1.0) and a
    soft tiebreaker among the rest so the simulated fleet spreads across
    regions. Reported carbon (``best.total_g`` and components) is unchanged.
    """
    if not candidates:
        raise ValueError("optimize() requires at least one candidate")

    if job.mode == "baseline":
        # Delegate to the carbon-blind LB module. Imported here to avoid a
        # circular import (baseline reuses score_slot).
        from api import baseline

        return baseline.pick(
            candidates, job, region_load=region_load,
            strategy=job.scheduler_strategy,
        )

    trace = [score_slot(slot, job) for slot in candidates]

    if job.mode == "naive":
        best = min(trace, key=lambda r: r.naive_g)
        return best, trace

    eligible = [r for r in trace if _filter_passes(r.slot, job.mode)]
    if not eligible:
        # No slot satisfies the hard filter — fall back to the unfiltered min
        # so the API always returns a decision. Caller can detect this by
        # inspecting whether `best.negative_price_active` matches the mode.
        eligible = trace

    eligible = _load_filter(eligible, region_load)
    best = min(eligible, key=lambda r: _load_adjusted_score(r, region_load))
    return best, trace
