"""Carbon-blind baseline scheduler.

Mimics what a real production load balancer does: pick a slot using a
traffic-engineering heuristic that has nothing to do with carbon. The slot
is then scored with the same honest carbon model the GreenShift optimizer
uses so the two side-by-side decisions are directly comparable.

Strategies (HAProxy / nginx vocabulary):

  - ``source_pin``   pin to ``job.source_region``; "run jobs near their data"
                    is the default in most enterprise stacks.
  - ``round_robin``  rotate across the candidate regions in order.
  - ``least_loaded`` pick the region with the most spare capacity.
  - ``random``       uniform over candidate regions.

Within the chosen region, always pick the *earliest* available slot — real
LBs don't time-shift. That's the single biggest delta vs GreenShift.
"""
from __future__ import annotations

import itertools
import random
from typing import Literal

from api.contracts import CandidateResult, CandidateSlot, JobManifest
from api.optimizer import score_slot

Strategy = Literal["source_pin", "round_robin", "least_loaded", "random"]

# Round-robin counter shared across the process. Real LBs keep this state
# per backend pool; we keep it global because the demo treats every
# candidate set as one pool.
_rr_counter = itertools.count()


def _score_honest(slot: CandidateSlot, job: JobManifest) -> CandidateResult:
    """Score a slot with the honest carbon model regardless of job.mode."""
    proxy = job.model_copy(update={"mode": "honest"})
    return score_slot(slot, proxy)


def _earliest_in_region(
    candidates: list[CandidateSlot], region: str
) -> CandidateSlot | None:
    in_region = [c for c in candidates if c.region == region]
    if not in_region:
        return None
    return min(in_region, key=lambda c: c.start_time)


def _candidate_regions(candidates: list[CandidateSlot]) -> list[str]:
    seen: list[str] = []
    for c in candidates:
        if c.region not in seen:
            seen.append(c.region)
    return seen


def _pick_source_pin(
    candidates: list[CandidateSlot], job: JobManifest
) -> CandidateSlot:
    pinned = _earliest_in_region(candidates, job.source_region)
    if pinned is not None:
        return pinned
    # Source region not in the allowed set — fall back to round-robin so
    # we don't crash. Mirrors how a real LB falls through health checks.
    return _pick_round_robin(candidates, job)


def _pick_round_robin(
    candidates: list[CandidateSlot], _job: JobManifest
) -> CandidateSlot:
    regions = _candidate_regions(candidates)
    idx = next(_rr_counter) % len(regions)
    return _earliest_in_region(candidates, regions[idx]) or candidates[0]


def _pick_least_loaded(
    candidates: list[CandidateSlot],
    _job: JobManifest,
    region_load: dict[str, float] | None,
) -> CandidateSlot:
    regions = _candidate_regions(candidates)
    if not region_load:
        return _earliest_in_region(candidates, regions[0]) or candidates[0]
    ranked = sorted(regions, key=lambda r: region_load.get(r, 0.0))
    return _earliest_in_region(candidates, ranked[0]) or candidates[0]


def _pick_random(
    candidates: list[CandidateSlot], _job: JobManifest
) -> CandidateSlot:
    regions = _candidate_regions(candidates)
    return _earliest_in_region(candidates, random.choice(regions)) or candidates[0]


def pick(
    candidates: list[CandidateSlot],
    job: JobManifest,
    region_load: dict[str, float] | None = None,
    strategy: Strategy = "source_pin",
) -> tuple[CandidateResult, list[CandidateResult]]:
    """Pick one slot via ``strategy``; return ``(picked_result, full_trace)``.

    The full trace is scored honestly so the dashboard waterfall can show
    every alternative the *real* LB never considered.
    """
    if not candidates:
        raise ValueError("baseline.pick() requires at least one candidate")

    if strategy == "source_pin":
        picked = _pick_source_pin(candidates, job)
    elif strategy == "round_robin":
        picked = _pick_round_robin(candidates, job)
    elif strategy == "least_loaded":
        picked = _pick_least_loaded(candidates, job, region_load)
    elif strategy == "random":
        picked = _pick_random(candidates, job)
    else:
        raise ValueError(f"unknown baseline strategy: {strategy}")

    trace = [_score_honest(slot, job) for slot in candidates]
    best = next((r for r in trace if r.slot is picked), trace[0])
    return best, trace
