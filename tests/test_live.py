"""Tests for api/live.py.

No real network. Adapters are replaced with synchronous fakes that mutate
the candidate slots deterministically. The TTL cache is reset between
tests via an autouse fixture so cache state never leaks across tests.
"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from api import live
from api.contracts import CandidateSlot, LiveSnapshot


# --- fixtures ---------------------------------------------------------------


_REGION_FIXTURE = {
    "DE": {
        "emaps": "DE",
        "entsoe_eic": "10Y1001A1001A83F",
        "lat": 52.52,
        "lng": 13.40,
        "aws_region": "eu-central-1",
        "azure_region": "germanywestcentral",
        "display_name": "Germany",
    },
    "FR": {
        "emaps": "FR",
        "entsoe_eic": "10YFR-RTE------C",
        "lat": 48.85,
        "lng": 2.35,
        "aws_region": "eu-west-3",
        "azure_region": "francecentral",
        "display_name": "France",
    },
}


@pytest.fixture(autouse=True)
def _clear_cache():
    """Reset the in-memory TTL cache between tests."""
    live._CACHE.clear()
    yield
    live._CACHE.clear()


class _NoopAdapter:
    """Adapter that hands the slots back unchanged."""

    name = "noop"

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        return slots


class _MixAdapter:
    """Adapter that writes a fixed generation mix into every slot."""

    name = "mix"

    def __init__(self, wind_mw: float, solar_mw: float, total_mw: float):
        self._wind = wind_mw
        self._solar = solar_mw
        self._total = total_mw

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        for s in slots:
            s.wind_mw = self._wind
            s.solar_mw = self._solar
            s.total_generation_mw = self._total
        return slots


class _FailingAdapter:
    """Adapter whose ``hydrate`` always raises."""

    name = "boom"

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        raise RuntimeError("synthetic adapter failure")


# --- tests ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_snapshot_returns_one_state_per_region():
    with patch("api.live.regions", return_value=_REGION_FIXTURE), \
         patch("api.live.all_adapters", return_value=[_NoopAdapter()]):
        bundle = await live.snapshot()

    assert isinstance(bundle, LiveSnapshot)
    assert len(bundle.regions) == 2
    codes = {r.region for r in bundle.regions}
    assert codes == {"DE", "FR"}


@pytest.mark.asyncio
async def test_snapshot_caches_within_ttl():
    spy = MagicMock(return_value=[_NoopAdapter()])
    with patch("api.live.regions", return_value=_REGION_FIXTURE), \
         patch("api.live.all_adapters", spy):
        first = await live.snapshot()
        second = await live.snapshot()

    # Second call should be served from cache — all_adapters() invoked only
    # on the first hydration pass.
    assert spy.call_count == 1
    assert first is second


@pytest.mark.asyncio
async def test_snapshot_cache_expires_after_ttl():
    spy = MagicMock(return_value=[_NoopAdapter()])
    # TTL = 0 forces every call to re-hydrate.
    with patch("api.live._TTL_SECONDS", 0), \
         patch("api.live.regions", return_value=_REGION_FIXTURE), \
         patch("api.live.all_adapters", spy):
        await live.snapshot()
        await live.snapshot()

    assert spy.call_count == 2


@pytest.mark.asyncio
async def test_snapshot_one_returns_region():
    with patch("api.live.regions", return_value=_REGION_FIXTURE), \
         patch("api.live.all_adapters", return_value=[_NoopAdapter()]):
        state = await live.snapshot_one("DE")

    assert state is not None
    assert state.region == "DE"
    assert state.lat == _REGION_FIXTURE["DE"]["lat"]
    assert state.lng == _REGION_FIXTURE["DE"]["lng"]
    assert state.display_name == "Germany"


@pytest.mark.asyncio
async def test_snapshot_one_returns_none_for_unknown_region():
    with patch("api.live.regions", return_value=_REGION_FIXTURE), \
         patch("api.live.all_adapters", return_value=[_NoopAdapter()]):
        state = await live.snapshot_one("XX")

    assert state is None


@pytest.mark.asyncio
async def test_renewable_share_pct_computed():
    adapter = _MixAdapter(wind_mw=600.0, solar_mw=200.0, total_mw=1000.0)
    with patch("api.live.regions", return_value=_REGION_FIXTURE), \
         patch("api.live.all_adapters", return_value=[adapter]):
        bundle = await live.snapshot()

    de = next(r for r in bundle.regions if r.region == "DE")
    assert de.renewable_share_pct == 80.0


@pytest.mark.asyncio
async def test_renewable_share_zero_when_no_generation_data():
    with patch("api.live.regions", return_value=_REGION_FIXTURE), \
         patch("api.live.all_adapters", return_value=[_NoopAdapter()]):
        bundle = await live.snapshot()

    for r in bundle.regions:
        assert r.renewable_share_pct == 0.0


@pytest.mark.asyncio
async def test_adapter_failure_does_not_break_snapshot():
    with patch("api.live.regions", return_value=_REGION_FIXTURE), \
         patch("api.live.all_adapters", return_value=[_FailingAdapter()]):
        bundle = await live.snapshot()

    assert isinstance(bundle, LiveSnapshot)
    assert len(bundle.regions) == 2
    # Defaults flow through when the adapter could not hydrate.
    for r in bundle.regions:
        assert r.intensity_g_per_kwh == 0.0
        assert r.renewable_share_pct == 0.0
