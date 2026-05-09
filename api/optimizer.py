"""Deterministic optimizer.

Given a hydrated list of candidate slots and a job, pick the best slot and
produce the full trace. Pure function, no I/O. Same inputs -> same output.

The LLM never enters this module.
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
CURTAILMENT_BONUS_GRAMS = 0.0       # TODO: tune; magnitude documented on slide


def marginal_intensity(grid_average: float, fossil_pct: float) -> float:
    """Marginal estimator. Documented as an upper bound, not precise."""
    if fossil_pct > FOSSIL_PCT_THRESHOLD:
        return GAS_MARGINAL_GCO2_PER_KWH
    return grid_average


def score_slot(slot: CandidateSlot, job: JobManifest) -> CandidateResult:
    """Compute the four cost components for one candidate."""
    intensity = marginal_intensity(slot.intensity_g_per_kwh, slot.fossil_pct)

    execution_g = job.estimated_kwh * intensity
    transfer_g = job.data_size_gb * NETWORK_KWH_PER_GB * intensity
    coldstart_g = COLD_START_KWH * intensity

    naive_g = job.estimated_kwh * slot.intensity_g_per_kwh

    curtailment_active = slot.curtailment_mwh > 0
    bonus = CURTAILMENT_BONUS_GRAMS if curtailment_active else 0.0
    total_g = execution_g + transfer_g + coldstart_g - bonus

    return CandidateResult(
        slot=slot,
        execution_g=execution_g,
        transfer_g=transfer_g,
        coldstart_g=coldstart_g,
        total_g=total_g,
        naive_g=naive_g,
        curtailment_active=curtailment_active,
    )


def optimize(
    candidates: list[CandidateSlot],
    job: JobManifest,
) -> tuple[CandidateResult, list[CandidateResult]]:
    """Score every candidate; return ``(best, full_trace)``.

    Selection rule by mode:
      - ``honest``, ``curtailment_only``  -> minimize ``total_g``
      - ``naive``                          -> minimize ``naive_g``
    """
    if not candidates:
        raise ValueError("optimize() requires at least one candidate")

    trace = [score_slot(slot, job) for slot in candidates]

    if job.mode == "naive":
        best = min(trace, key=lambda r: r.naive_g)
    else:
        best = min(trace, key=lambda r: r.total_g)
    return best, trace
