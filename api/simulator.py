"""In-process traffic simulator.

Generates a steady stream of synthetic jobs and submits each one *twice* —
once via ``mode="baseline"`` (carbon-blind LB strawman) and once via
``mode="honest"`` (GreenShift). Same base ``job_id`` carries a ``-base`` and
``-gs`` suffix so the dashboard can pair the two decisions and display
side-by-side savings.

Why in-process: the demo runs under one ``uvicorn`` process. A separate
loop-back HTTP simulator works (see ``scripts/load_balancer.py``) but
doubles the per-job cost and requires a third terminal. Calling
``orchestrator.run`` directly is faster and means the dashboard's
"jobs/min" knob is honest.

State is per-process and resets on restart.
"""
from __future__ import annotations

import asyncio
import logging
import random
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from api import orchestrator
from api.contracts import Compute, JobManifest

log = logging.getLogger("greenshift.simulator")


# --- synth distributions ----------------------------------------------------

# Teams seeded by scripts/init_db.py. Only these have budgets, so anything
# else gets refused by api.budget and pollutes the comparison.
TEAMS = ["acme-research", "acme-platform"]

# A wider region pool than scenarios.py — gives the optimizer more room to
# find clean slots. Subset of regions seeded in db/schema.sql.
REGION_POOL = [
    "DE", "DK1", "ES", "FR", "GB", "NL", "BE", "PL",
    "SE3", "FI", "NO2", "PT", "IT-NORD",
]

# Geographic clusters. Real production jobs almost never have
# allowed_regions spanning the entire continent — data-residency,
# latency, and customer-data laws keep most workloads inside one
# cluster. Drawing ``allowed_regions`` from a single cluster is what
# bounds the savings to a realistic 25-45% range; without it the
# optimizer routes every job to FR or NO2 and the saved-by-routing
# headline shoots above 80%, which oversells GreenShift.
REGION_CLUSTERS: list[list[str]] = [
    # Iberia + south-west — Atlantic-facing clean grids.
    ["FR", "ES", "PT"],
    # Central / Benelux — mixed gas + nuclear + interconnects.
    ["DE", "NL", "BE", "DK1"],
    # Nordic — heavy hydro + nuclear, very clean.
    ["SE3", "FI", "NO2", "DK1"],
    # British Isles + neighbours.
    ["GB", "NL", "FR"],
    # Eastern + Italy — coal-leaning baseload.
    ["PL", "DE", "IT-NORD"],
]

PRIORITIES = ["low", "low", "medium", "medium", "high"]
GPUS = [None, None, None, None, "A100"]

# Distribution of baseline scheduler strategies. Real production load
# balancers mix policies — some teams pin to source for data-locality,
# others round-robin for fairness, others least-loaded for utilization.
# Modelling 100% source_pin made GreenShift look ~85% better on the
# cumulative chart, which is unrealistic; mixing brings the headline
# closer to what an honest A/B against a real fleet would show.
BASELINE_STRATEGIES = (
    ["source_pin"]   * 40 +
    ["round_robin"]  * 35 +
    ["least_loaded"] * 25
)

# Default cadence — 1 job every ~10s on average. Each job triggers TWO
# orchestrator.run calls (baseline + greenshift), so wall-clock load is
# roughly twice that. Adapter caches absorb the per-call hydration cost.
DEFAULT_INTERVAL_S = 10.0


# --- state ------------------------------------------------------------------


@dataclass
class _SimState:
    running: bool = False
    interval_s: float = DEFAULT_INTERVAL_S
    started_at: datetime | None = None
    jobs_generated: int = 0
    pairs_completed: int = 0
    last_error: str = ""
    last_pair_at: datetime | None = None
    task: asyncio.Task | None = field(default=None, repr=False)


_STATE = _SimState()
_LOCK = asyncio.Lock()


# --- job generation ---------------------------------------------------------


def _synth_job(base_id: str, mode: str) -> JobManifest:
    """Build one manifest. Same base_id keys both modes together.

    Region pool subsetting is intentionally biased toward 3-5 regions per
    job so source-pin (the LB strawman) actually gets to fall back when
    the source isn't allowed. Otherwise pinning would always succeed and
    the comparison would understate GreenShift's value.
    """
    cluster = random.choice(REGION_CLUSTERS)
    # Keep allowed inside the cluster — geographic coherence matters
    # for data-residency / latency. Take 2-4 regions from the cluster.
    pool_size = random.randint(2, min(4, len(cluster)))
    allowed = random.sample(cluster, pool_size)
    source = random.choice(allowed)
    deadline_h = random.randint(2, 24)

    return JobManifest(
        job_id=f"{base_id}-{'base' if mode == 'baseline' else 'gs'}",
        deadline=datetime.now(timezone.utc) + timedelta(hours=deadline_h),
        compute=Compute(
            cpu=random.choice([2, 4, 8, 16]),
            memory_gb=random.choice([4, 8, 16, 32]),
            gpu=random.choice(GPUS),
        ),
        estimated_kwh=round(random.uniform(0.5, 8.0), 3),
        data_size_gb=round(random.uniform(0.0, 30.0), 2),
        source_region=source,
        allowed_regions=allowed,
        priority=random.choice(PRIORITIES),
        team=random.choice(TEAMS),
        mode=mode,  # type: ignore[arg-type]
        scheduler_strategy=random.choice(BASELINE_STRATEGIES),
    )


async def _run_one_pair() -> None:
    base_id = f"sim-{uuid.uuid4().hex[:10]}"
    baseline_job = _synth_job(base_id, mode="baseline")
    greenshift_job = _synth_job(base_id, mode="honest")
    # Identical input space for both runs (same base_id ensures the synth
    # is deterministic via the seed-equivalent allowed regions). Realised
    # by re-using fields from baseline_job.
    greenshift_job = greenshift_job.model_copy(update={
        "deadline": baseline_job.deadline,
        "compute": baseline_job.compute,
        "estimated_kwh": baseline_job.estimated_kwh,
        "data_size_gb": baseline_job.data_size_gb,
        "source_region": baseline_job.source_region,
        "allowed_regions": baseline_job.allowed_regions,
        "priority": baseline_job.priority,
        "team": baseline_job.team,
    })

    try:
        # Run sequentially so adapter caches stay hot for the second call.
        await orchestrator.run(baseline_job)
        await orchestrator.run(greenshift_job)
    except Exception as exc:  # noqa: BLE001
        _STATE.last_error = f"{type(exc).__name__}: {exc}"
        log.warning("simulator pair failed: %s", exc)
        return

    _STATE.pairs_completed += 1
    _STATE.last_pair_at = datetime.now(timezone.utc)
    _STATE.jobs_generated += 2


async def _loop() -> None:
    log.info("simulator loop started; interval=%.1fs", _STATE.interval_s)
    while _STATE.running:
        t0 = time.monotonic()
        await _run_one_pair()
        # Poisson-ish jitter around the configured mean — caps so a single
        # tail draw doesn't stall the demo for a minute.
        target = _STATE.interval_s
        jitter = random.expovariate(1.0 / target) if target > 0 else 0.0
        sleep_for = max(0.5, min(jitter, target * 3))
        elapsed = time.monotonic() - t0
        sleep_for = max(0.1, sleep_for - elapsed)
        try:
            await asyncio.sleep(sleep_for)
        except asyncio.CancelledError:
            break
    log.info("simulator loop exited; pairs=%d", _STATE.pairs_completed)


# --- public facade ----------------------------------------------------------


async def start(interval_s: float | None = None) -> dict:
    async with _LOCK:
        if _STATE.running:
            return state()
        if interval_s is not None and interval_s > 0:
            _STATE.interval_s = float(interval_s)
        _STATE.running = True
        _STATE.started_at = datetime.now(timezone.utc)
        _STATE.last_error = ""
        _STATE.task = asyncio.create_task(_loop(), name="greenshift-simulator")
    return state()


async def stop() -> dict:
    async with _LOCK:
        if not _STATE.running:
            return state()
        _STATE.running = False
        task = _STATE.task
        _STATE.task = None
    if task:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass
    return state()


async def set_interval(interval_s: float) -> dict:
    if interval_s <= 0:
        raise ValueError("interval_s must be > 0")
    async with _LOCK:
        _STATE.interval_s = float(interval_s)
    return state()


def state() -> dict:
    started = _STATE.started_at.isoformat() if _STATE.started_at else None
    last_pair = _STATE.last_pair_at.isoformat() if _STATE.last_pair_at else None
    return {
        "running": _STATE.running,
        "interval_s": _STATE.interval_s,
        "started_at": started,
        "jobs_generated": _STATE.jobs_generated,
        "pairs_completed": _STATE.pairs_completed,
        "last_pair_at": last_pair,
        "last_error": _STATE.last_error,
    }
