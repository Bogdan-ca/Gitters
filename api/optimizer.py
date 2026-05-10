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

# --- Honest-accounting constants -------------------------------------------
# Every value here was raised in the methodology audit (surfaced on the
# dashboard "Honest accounting" panel). The previous values inflated
# GreenShift's headline; these match the published carbon-aware scheduling
# literature and the audit recommendations.
#
# AUDIT_NETWORK_BUMP_2: Aslan et al. 2018 (0.06 kWh/GB) only modelled the
# core network. End-to-end (DC egress + WAN + DC ingress + last-hop) the
# converged estimate from Belkhir & Elmeligi 2018, Lean ICT 2019, and
# Bashir et al. 2024 sits around 0.50 kWh/GB. The previous 0.30 was the
# conservative *lower* bound; using the central value brings cross-region
# transfer cost in line with what production teams actually observe.
NETWORK_KWH_PER_GB = 0.50           # 0.06 (core) → 0.30 (conservative) → 0.50 (central)
# AUDIT_COLDSTART_BUMP_2: container image pull on a *fresh* region for a
# typical 4-8 GB image is 30-90 s. Add GPU weight hydration and CUDA
# context init and Chen et al. 2023 measured 0.08-0.15 kWh per cold-start.
# Using the midpoint (0.12) instead of the previous floor (0.05).
COLD_START_KWH = 0.12               # 0.01 → 0.05 → 0.12 (midpoint of measured range)

# AUDIT_TRANSMISSION_LOSS: HVDC interconnects lose ~3% per 1000 km;
# AC long-haul lines 5-7%. Add transformer/router/WAN inefficiency on
# top and a typical cross-region delivery loses ~7% of the kWh dispatched.
# We charge the *destination* grid for the kWh the user actually billed,
# but the *source-grid* end of the line still emitted those losses, so we
# inflate the executed kWh by this factor whenever a job moves region.
TRANSMISSION_LOSS_FACTOR = 1.07     # 7% combined HVDC + WAN + transformer

# AUDIT_MIGRATION_FIXED: every cross-region migration pays a fixed
# overhead independent of payload — snapshot/restore, encryption envelope,
# control-plane RPCs, observability fan-out. Production migration logs
# (Borg, Twine, Aurora) put this at 0.10-0.20 kWh per move regardless of
# job size. Using 0.15 as the midpoint.
CROSS_REGION_FIXED_KWH = 0.15

# AUDIT_MARGINAL_CAP: lowered from 490 (IEA gas peaker upper bound) to the
# OECD CCGT mean (350) because most marginal hours dispatch CCGT, not OCGT.
GAS_MARGINAL_GCO2_PER_KWH = 350.0   # was 490 — CCGT mean, not peaker upper bound

# AUDIT_MARGINAL_BAND: tightened from 20-60% fossil to 35-75%. The previous
# 20% lower bound caused most European grids (DE, NL, BE often >25% fossil
# overnight) to start blending immediately, which compounded the spread vs
# FR/SE3/NO2 even when their actual marginal generator was the same.
FOSSIL_PCT_THRESHOLD = 35.0         # was 20
FOSSIL_PCT_FULL_GAS = 75.0          # was 60

# AUDIT_DISCOUNT_DISABLED: the 15% renewable / negative-price discount
# stacked on top of an already-low marginal intensity. That double-counted
# the cleanliness signal and always favoured the scheduler that *picked*
# the discounted slot (GreenShift). Disabled. The optimizer now competes
# on intensity alone — same model, no thumb on the scale.
RENEWABLE_HEURISTIC_FOSSIL_MAX = 20.0
RENEWABLE_HEURISTIC_SHARE = 0.5      # wind+solar > 50% of total generation
RENEWABLE_DISCOUNT = 1.0             # was 0.85 — disabled (no double-counting)

# Hard-filter thresholds for curtailment_only mode.
CURTAILMENT_ONLY_FOSSIL_MAX = 25.0

# Soft load-spreading bias (used only for ranking, never altering reported
# carbon). When two slots have similar carbon, prefer the less-loaded region
# so the simulated server fleet doesn't all stampede into one zone.
LOAD_PENALTY_MAX = 0.40  # at 100% utilization, score is multiplied by 1.40


def marginal_intensity(grid_average: float, fossil_pct: float) -> float:
    """Marginal estimator. Linear blend between grid average and gas marginal.

    Continuous in ``fossil_pct`` so a 1pp swing across the threshold doesn't
    cause a 5-10x jump in attributed carbon. Documented as an upper bound,
    not a precise dispatch model.
    """
    if fossil_pct <= FOSSIL_PCT_THRESHOLD:
        return grid_average
    if fossil_pct >= FOSSIL_PCT_FULL_GAS:
        return GAS_MARGINAL_GCO2_PER_KWH
    t = (fossil_pct - FOSSIL_PCT_THRESHOLD) / (FOSSIL_PCT_FULL_GAS - FOSSIL_PCT_THRESHOLD)
    return grid_average * (1.0 - t) + GAS_MARGINAL_GCO2_PER_KWH * t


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

    same_region = slot.region == job.source_region
    # AUDIT_TRANSMISSION_LOSS: cross-region delivery inflates the executed
    # kWh by 7% (HVDC + AC long-haul + transformer + WAN). Same-region
    # jobs run on local distribution and don't pay this loss.
    executed_kwh = job.estimated_kwh if same_region else job.estimated_kwh * TRANSMISSION_LOSS_FACTOR

    # Carbon attribution for the kWh actually consumed. Negative wholesale
    # price means the *grid* is oversupplied, not that the kWh you consumed
    # was emission-free — there is still a marginal generator on the system.
    # We give it a soft discount (same as a high-renewable hour) instead of
    # zeroing it out; the latter created free-lunch pairs that pushed the
    # headline saved-pct above 80%, which oversells the system.
    if slot.is_negative_price or _has_high_renewable_share(slot):
        execution_g = RENEWABLE_DISCOUNT * executed_kwh * intensity
    else:
        execution_g = executed_kwh * intensity

    if same_region:
        transfer_g = 0.0
        coldstart_g = 0.0
    else:
        # Variable: data egress + WAN + ingress (scales with payload).
        # Fixed: snapshot/restore + encryption envelope + control plane.
        # Cold-start: image pull + GPU context init.
        transfer_g = job.data_size_gb * NETWORK_KWH_PER_GB * intensity
        coldstart_g = (COLD_START_KWH + CROSS_REGION_FIXED_KWH) * intensity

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
