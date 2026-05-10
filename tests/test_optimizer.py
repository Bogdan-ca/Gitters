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


def test_negative_price_mode_prefers_negative_price_slot():
    job = make_job(mode="negative_price", source_region="DE",
                   allowed_regions=["DE", "FR", "ES"])
    base = datetime(2026, 5, 9, 12, 0, tzinfo=timezone.utc)
    slots = [
        # FR is normally cleanest, but ES has a negative-price slot which
        # should win in negative_price mode.
        CandidateSlot(region="FR", start_time=base, intensity_g_per_kwh=80.0,
                      fossil_pct=10.0, day_ahead_price_eur_per_mwh=20.0),
        CandidateSlot(region="ES", start_time=base, intensity_g_per_kwh=200.0,
                      fossil_pct=15.0, day_ahead_price_eur_per_mwh=-18.0,
                      is_negative_price=True),
    ]
    best, _ = optimize(slots, job)
    assert best.slot.region == "ES"
    # Renewable / negative-price discount is disabled (post-audit, no
    # double-counting). Cross-region delivery inflates kWh by 7%
    # (transmission loss). 10 * 1.07 * 200 = 2140 g.
    assert best.execution_g == 2140.0
    assert best.negative_price_active is True


def test_negative_price_mode_falls_back_when_no_negative_slots():
    job = make_job(mode="negative_price")
    slots = make_slots()  # none flagged is_negative_price
    best, _ = optimize(slots, job)
    # Falls back to global minimum so the endpoint still returns a decision.
    assert best.slot.region == "FR"  # FR is cleanest


def test_honest_mode_negative_price_no_longer_discounts():
    """Post-audit: discount disabled, intensity competes alone.

    Same-region slot pays no transmission loss / transfer / cold-start —
    only the raw 10 kWh × 200 g/kWh = 2000 g.
    """
    job = make_job(mode="honest", source_region="ES",
                   allowed_regions=["ES"])
    base = datetime(2026, 5, 9, 12, 0, tzinfo=timezone.utc)
    slots = [
        CandidateSlot(region="ES", start_time=base, intensity_g_per_kwh=200.0,
                      fossil_pct=15.0, is_negative_price=True,
                      day_ahead_price_eur_per_mwh=-18.0),
    ]
    best, _ = optimize(slots, job)
    assert best.execution_g == 2000.0
    assert best.total_g == 2000.0


def test_renewable_share_heuristic_no_longer_discounts():
    """Post-audit: high-renewable share no longer triggers a 15% discount."""
    job = make_job(mode="honest", source_region="DE",
                   allowed_regions=["DE"], estimated_kwh=10.0, data_size_gb=0.0)
    base = datetime(2026, 5, 9, 12, 0, tzinfo=timezone.utc)
    slot = CandidateSlot(
        region="DE", start_time=base, intensity_g_per_kwh=200.0, fossil_pct=15.0,
        wind_mw=600.0, solar_mw=200.0, total_generation_mw=1000.0,  # 80% renewable
    )
    best, _ = optimize([slot], job)
    assert best.execution_g == 2000.0
    assert best.curtailment_active is True


def test_cross_region_pays_transmission_loss_and_fixed_overhead():
    """Cross-region migration inflates kWh 7% and pays a fixed envelope.

    Job: 10 kWh, 20 GB payload, source=DE, picked=FR.
    FR intensity 80 g/kWh, low-fossil → no marginal blend, no discount.
      execution = 10 * 1.07 * 80 = 856 g    (transmission loss)
      transfer  = 20 * 0.50 * 80 = 800 g    (end-to-end network)
      coldstart = (0.12 + 0.15) * 80 = 21.6 g  (image pull + fixed envelope)
      total     = 1677.6 g
    """
    job = make_job(mode="honest", source_region="DE",
                   allowed_regions=["DE", "FR"],
                   estimated_kwh=10.0, data_size_gb=20.0)
    base = datetime(2026, 5, 9, 12, 0, tzinfo=timezone.utc)
    fr = CandidateSlot(region="FR", start_time=base, intensity_g_per_kwh=80.0,
                       fossil_pct=10.0)
    de = CandidateSlot(region="DE", start_time=base, intensity_g_per_kwh=400.0,
                       fossil_pct=50.0)
    best, _ = optimize([fr, de], job)
    assert best.slot.region == "FR"
    assert round(best.execution_g, 2) == 856.00
    assert round(best.transfer_g, 2) == 800.00
    assert round(best.coldstart_g, 2) == 21.60
    assert round(best.total_g, 2) == 1677.60
