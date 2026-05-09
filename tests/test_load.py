"""Unit tests for the in-memory fleet simulator in ``api/load.py``.

The module owns a process-global ``_TRACKER``; we wipe its ``_state`` between
tests with an autouse fixture so each test starts on a clean slate.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from api import load as load_module
from api.load import (
    LoadSnapshot,
    _LoadTracker,
    _percentile,
    _TRACKER,
    configure,
    record_assignment,
    snapshot,
    utilization_map,
)


@pytest.fixture(autouse=True)
def _reset_tracker_state():
    """Wipe the module-level tracker before every test."""
    _TRACKER._state.clear()
    yield
    _TRACKER._state.clear()


# --- configure / utilization ------------------------------------------------


@pytest.mark.asyncio
async def test_configure_is_idempotent():
    await configure(["DE"])
    await configure(["DE"])
    assert list(_TRACKER._state.keys()) == ["DE"]


@pytest.mark.asyncio
async def test_utilization_map_returns_zero_when_idle():
    assert await utilization_map(["DE"]) == {"DE": 0.0}


# --- record_assignment ------------------------------------------------------


@pytest.mark.asyncio
async def test_record_assignment_accepts_within_capacity():
    await configure(["DE"])
    outcome = await record_assignment("DE")

    assert outcome.accepted is True
    assert outcome.rejected is False
    assert outcome.region == "DE"

    state = _TRACKER._state["DE"]
    assert state.total_accepted == 1
    assert state.active == 1


@pytest.mark.asyncio
async def test_record_assignment_rejects_when_saturated():
    await configure(["ES"])  # capacity 8 per personality table
    capacity = _TRACKER._state["ES"].cfg.capacity
    assert capacity == 8

    for _ in range(capacity):
        out = await record_assignment("ES")
        assert out.accepted is True

    overflow = await record_assignment("ES")
    assert overflow.accepted is False
    assert overflow.rejected is True

    state = _TRACKER._state["ES"]
    assert state.total_rejected == 1
    assert state.total_accepted == capacity


@pytest.mark.asyncio
async def test_chaos_errors_are_independent_of_acceptance(monkeypatch):
    """error_rate=1.0 → every accept must come back ``failed=True``.

    The slot is still held (active increments) — chaos only affects the
    eventual completion status, not the acceptance decision.
    """
    test_region = "TESTCHAOS"
    monkeypatch.setitem(
        load_module._REGION_PERSONALITY,
        test_region,
        {
            "capacity": 4,
            "base_latency_ms": 10,
            "jitter_ms": 0,
            "error_rate": 1.0,
        },
    )

    await configure([test_region])
    outcome = await record_assignment(test_region)

    assert outcome.accepted is True
    assert outcome.failed is True
    # And the slot is held — active count went up.
    assert _TRACKER._state[test_region].active == 1


@pytest.mark.asyncio
async def test_release_decrements_active():
    await configure(["DE"])
    out = await record_assignment("DE")
    assert out.accepted is True
    assert _TRACKER._state["DE"].active == 1

    await _TRACKER._release("DE", failed=False)

    state = _TRACKER._state["DE"]
    assert state.active == 0
    assert state.total_completed == 1
    assert state.total_failed == 0


# --- snapshot ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_snapshot_returns_per_region_state():
    await configure(["FR", "DE"])  # configured in non-alpha order on purpose
    await record_assignment("DE")
    await record_assignment("FR")

    snaps = await snapshot()

    assert isinstance(snaps, list)
    assert all(isinstance(s, LoadSnapshot) for s in snaps)
    # snapshot() sorts alphabetically by region code.
    assert [s.region for s in snaps] == ["DE", "FR"]
    for s in snaps:
        assert s.capacity > 0
        assert s.total_accepted == 1
        assert s.active == 1
        assert 0.0 <= s.utilization <= 1.0


# --- env overrides ----------------------------------------------------------


@pytest.mark.asyncio
async def test_capacity_overrides_via_env(monkeypatch):
    monkeypatch.setenv("GREENSHIFT_CAPACITY", "DE=5,FR=3")
    fresh = _LoadTracker()
    await fresh.configure(["DE", "FR"])

    assert fresh._state["DE"].cfg.capacity == 5
    assert fresh._state["FR"].cfg.capacity == 3


# --- helpers ----------------------------------------------------------------


def test_percentile_helper():
    assert _percentile([1, 2, 3, 4, 5], 50) == 3
    assert _percentile([], 50) == 0.0


def test_load_snapshot_as_dict_serializes_floats():
    snap = LoadSnapshot(
        region="DE",
        active=1,
        capacity=10,
        utilization=0.123456,
        total_accepted=1,
        total_completed=0,
        total_failed=0,
        total_rejected=0,
        p50_latency_ms=12.345,
        p95_latency_ms=67.890,
        base_latency_ms=80.0,
        error_rate=0.01,
    )
    d = snap.as_dict()
    assert d["utilization"] == 0.123
    assert d["p50_latency_ms"] == 12.3
    assert d["region"] == "DE"
