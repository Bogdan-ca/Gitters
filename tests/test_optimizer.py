"""Smoke tests for the deterministic optimizer core.

No DB, no network, no API key required.
"""
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from api.contracts import CandidateSlot, Compute, JobManifest
from api.optimizer import optimize


def make_job(mode: str = "honest", **overrides) -> JobManifest:
    defaults = dict(
        job_id="test-job",
        deadline=datetime.now(timezone.utc) + timedelta(hours=12),
        compute=Compute(cpu=4, memory_gb=8),
        estimated_kwh=10.0,
        data_size_gb=5.0,
        source_region="DE",
        allowed_regions=["DE", "FR", "ES"],
        priority="medium",
        team="acme-research",
        mode=mode,
    )
    defaults.update(overrides)
    return JobManifest(**defaults)


def make_slots() -> list[CandidateSlot]:
    base = datetime(2026, 5, 9, 12, 0, tzinfo=timezone.utc)
    return [
        CandidateSlot(region="DE", start_time=base, intensity_g_per_kwh=400.0,
                      fossil_pct=50.0, curtailment_mwh=0.0),
        CandidateSlot(region="FR", start_time=base, intensity_g_per_kwh=80.0,
                      fossil_pct=10.0, curtailment_mwh=0.0),
        CandidateSlot(region="ES", start_time=base, intensity_g_per_kwh=200.0,
                      fossil_pct=15.0, curtailment_mwh=0.0),
    ]


def test_optimize_returns_best_and_trace():
    job = make_job()
    slots = make_slots()
    best, trace = optimize(slots, job)

    assert len(trace) == 3
    assert all(best.total_g <= r.total_g for r in trace)


def test_optimize_is_deterministic():
    job = make_job()
    slots = make_slots()

    best_a, trace_a = optimize(slots, job)
    best_b, trace_b = optimize(slots, job)

    assert best_a == best_b
    assert trace_a == trace_b


def test_naive_mode_picks_min_naive():
    job = make_job(mode="naive")
    slots = make_slots()

    best, trace = optimize(slots, job)
    min_naive = min(r.naive_g for r in trace)

    assert best.naive_g == min_naive
