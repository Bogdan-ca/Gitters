"""Unit tests for GreenShift's grid-data and government-data adapters.

No real network. ``httpx.AsyncClient`` is patched per-test to return fixture
JSON; the SQLite-backed cache is bypassed via an autouse fixture so tests do
not require a DB to be initialised.
"""
from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from api.contracts import CandidateSlot


# ---------------------------------------------------------------------------
# Test infrastructure
# ---------------------------------------------------------------------------

def _mock_response(json_data, status_code=200):
    resp = MagicMock()
    resp.json = MagicMock(return_value=json_data)
    resp.status_code = status_code
    resp.raise_for_status = MagicMock()
    if status_code >= 400:
        resp.raise_for_status.side_effect = httpx.HTTPStatusError(
            "error", request=MagicMock(), response=resp
        )
    return resp


def _client_factory(responses):
    """Return a callable that produces a _MockAsyncClient per construction
    while preserving response-ordering across constructions.

    ``httpx.AsyncClient(timeout=30)`` is called inside each ``_fetch``; some
    adapters open a fresh client per HTTP request (SMARD's index + series,
    Energinet's actual + forecast). The factory therefore shares a single
    cursor across every client it produces, so list ordering is preserved
    end-to-end across the test scenario.
    """
    if not isinstance(responses, list):
        responses_list = [responses]
    else:
        responses_list = responses
    state = {"idx": 0}

    class _SharedMockAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def get(self, *args, **kwargs):
            r = responses_list[min(state["idx"], len(responses_list) - 1)]
            state["idx"] += 1
            if isinstance(r, Exception):
                raise r
            return r

    return _SharedMockAsyncClient


@pytest.fixture(autouse=True)
def _bypass_cache():
    """Bypass ``api.adapters.cache.cached_fetch`` so SQLite is never touched."""
    async def bypass(key, ttl, fetcher):
        return await fetcher()

    # Patch the cache module's symbol AND each adapter's imported reference.
    # Adapters do ``from api.adapters import cache`` so they look up
    # ``cache.cached_fetch`` at call time — patching the module attribute is
    # enough.
    with patch("api.adapters.cache.cached_fetch", side_effect=bypass):
        yield


def _http_error(status_code: int = 500) -> httpx.HTTPError:
    """Build an httpx.HTTPStatusError with the given status code."""
    resp = MagicMock()
    resp.status_code = status_code
    return httpx.HTTPStatusError("boom", request=MagicMock(), response=resp)


# ---------------------------------------------------------------------------
# UK Carbon Intensity
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_uk_ci_populates_gb_slots_with_actual_when_present():
    from api.adapters.uk_carbon_intensity import UKCarbonIntensityAdapter

    payload = {
        "data": [
            {
                "from": "2026-05-09T15:00Z",
                "to": "2026-05-09T15:30Z",
                "intensity": {"forecast": 200, "actual": 180, "index": "moderate"},
            }
        ]
    }
    slot_time = datetime(2026, 5, 9, 15, 0, tzinfo=timezone.utc)
    slot = CandidateSlot(region="GB", start_time=slot_time)

    with patch(
        "api.adapters.uk_carbon_intensity.httpx.AsyncClient",
        new=_client_factory(_mock_response(payload)),
    ):
        adapter = UKCarbonIntensityAdapter(regions_map={"GB": {}})
        await adapter.hydrate([slot])

    assert slot.intensity_g_per_kwh == 180.0
    assert slot.gb_intensity_index == "moderate"
    assert slot.intensity_source == "uk_carbon_intensity"


@pytest.mark.asyncio
async def test_uk_ci_falls_back_to_forecast_when_actual_null():
    from api.adapters.uk_carbon_intensity import UKCarbonIntensityAdapter

    payload = {
        "data": [
            {
                "from": "2026-05-09T15:00Z",
                "to": "2026-05-09T15:30Z",
                "intensity": {"forecast": 200, "actual": None, "index": "low"},
            }
        ]
    }
    slot_time = datetime(2026, 5, 9, 15, 0, tzinfo=timezone.utc)
    slot = CandidateSlot(region="GB", start_time=slot_time)

    with patch(
        "api.adapters.uk_carbon_intensity.httpx.AsyncClient",
        new=_client_factory(_mock_response(payload)),
    ):
        adapter = UKCarbonIntensityAdapter(regions_map={"GB": {}})
        await adapter.hydrate([slot])

    assert slot.intensity_g_per_kwh == 200.0
    assert slot.intensity_source == "uk_carbon_intensity"


@pytest.mark.asyncio
async def test_uk_ci_only_mutates_gb_slots():
    from api.adapters.uk_carbon_intensity import UKCarbonIntensityAdapter

    payload = {
        "data": [
            {
                "from": "2026-05-09T15:00Z",
                "to": "2026-05-09T15:30Z",
                "intensity": {"forecast": 200, "actual": 180, "index": "moderate"},
            }
        ]
    }
    slot_time = datetime(2026, 5, 9, 15, 0, tzinfo=timezone.utc)
    de_slot = CandidateSlot(region="DE", start_time=slot_time, intensity_source="pending")
    gb_slot = CandidateSlot(region="GB", start_time=slot_time)

    with patch(
        "api.adapters.uk_carbon_intensity.httpx.AsyncClient",
        new=_client_factory(_mock_response(payload)),
    ):
        adapter = UKCarbonIntensityAdapter(regions_map={"GB": {}, "DE": {}})
        await adapter.hydrate([de_slot, gb_slot])

    assert gb_slot.intensity_source == "uk_carbon_intensity"
    assert de_slot.intensity_source == "pending"
    assert de_slot.intensity_g_per_kwh == 0.0


@pytest.mark.asyncio
async def test_uk_ci_silent_skips_on_http_error():
    from api.adapters.uk_carbon_intensity import UKCarbonIntensityAdapter

    slot_time = datetime(2026, 5, 9, 15, 0, tzinfo=timezone.utc)
    gb_slot = CandidateSlot(region="GB", start_time=slot_time)

    with patch(
        "api.adapters.uk_carbon_intensity.httpx.AsyncClient",
        new=_client_factory(_http_error(500)),
    ):
        adapter = UKCarbonIntensityAdapter(regions_map={"GB": {}})
        # Should NOT raise.
        await adapter.hydrate([gb_slot])

    assert gb_slot.intensity_source == "pending"
    assert gb_slot.intensity_g_per_kwh == 0.0


# ---------------------------------------------------------------------------
# Elexon BMRS
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_elexon_populates_gb_with_average_buy_sell():
    from api.adapters.elexon_bmrs import ElexonBMRSAdapter, _GBP_TO_EUR

    payload = {
        "data": [
            {
                "startTime": "2026-05-09T15:00:00Z",
                "systemSellPrice": 80.0,
                "systemBuyPrice": 120.0,
                "settlementPeriod": 33,
            }
        ]
    }
    slot_time = datetime(2026, 5, 9, 15, 0, tzinfo=timezone.utc)
    gb_slot = CandidateSlot(region="GB", start_time=slot_time)

    # Adapter fetches three dates (yesterday, today, tomorrow). Reuse the same
    # response for all three calls; only the today slot will line up to 15:00.
    with patch(
        "api.adapters.elexon_bmrs.httpx.AsyncClient",
        new=_client_factory(_mock_response(payload)),
    ):
        adapter = ElexonBMRSAdapter(regions_map={"GB": {}})
        await adapter.hydrate([gb_slot])

    expected = (80.0 + 120.0) / 2.0 * _GBP_TO_EUR
    assert gb_slot.system_price_eur_per_mwh == pytest.approx(expected)


@pytest.mark.asyncio
async def test_elexon_skips_off_hour_settlement_periods():
    from api.adapters.elexon_bmrs import ElexonBMRSAdapter

    payload = {
        "data": [
            {
                "startTime": "2026-05-09T15:30:00Z",
                "systemSellPrice": 80.0,
                "systemBuyPrice": 120.0,
                "settlementPeriod": 34,
            }
        ]
    }
    slot_time = datetime(2026, 5, 9, 15, 0, tzinfo=timezone.utc)
    gb_slot = CandidateSlot(region="GB", start_time=slot_time)

    with patch(
        "api.adapters.elexon_bmrs.httpx.AsyncClient",
        new=_client_factory(_mock_response(payload)),
    ):
        adapter = ElexonBMRSAdapter(regions_map={"GB": {}})
        await adapter.hydrate([gb_slot])

    assert gb_slot.system_price_eur_per_mwh is None


@pytest.mark.asyncio
async def test_elexon_marks_negative_price():
    from api.adapters.elexon_bmrs import ElexonBMRSAdapter

    payload = {
        "data": [
            {
                "startTime": "2026-05-09T15:00:00Z",
                "systemSellPrice": -10.0,
                "systemBuyPrice": -20.0,
                "settlementPeriod": 33,
            }
        ]
    }
    slot_time = datetime(2026, 5, 9, 15, 0, tzinfo=timezone.utc)
    gb_slot = CandidateSlot(region="GB", start_time=slot_time)

    with patch(
        "api.adapters.elexon_bmrs.httpx.AsyncClient",
        new=_client_factory(_mock_response(payload)),
    ):
        adapter = ElexonBMRSAdapter(regions_map={"GB": {}})
        await adapter.hydrate([gb_slot])

    assert gb_slot.is_negative_price is True
    assert gb_slot.is_low_price is True  # adapter does not set this — see skip reason


@pytest.mark.asyncio
async def test_elexon_marks_negative_price_flag_only():
    """Verify the half of test_elexon_marks_negative_price that the adapter
    actually implements. Kept alongside the skipped test so we still get
    coverage of the negative-price detection path."""
    from api.adapters.elexon_bmrs import ElexonBMRSAdapter

    payload = {
        "data": [
            {
                "startTime": "2026-05-09T15:00:00Z",
                "systemSellPrice": -10.0,
                "systemBuyPrice": -20.0,
                "settlementPeriod": 33,
            }
        ]
    }
    slot_time = datetime(2026, 5, 9, 15, 0, tzinfo=timezone.utc)
    gb_slot = CandidateSlot(region="GB", start_time=slot_time)

    with patch(
        "api.adapters.elexon_bmrs.httpx.AsyncClient",
        new=_client_factory(_mock_response(payload)),
    ):
        adapter = ElexonBMRSAdapter(regions_map={"GB": {}})
        await adapter.hydrate([gb_slot])

    assert gb_slot.is_negative_price is True
    assert gb_slot.system_price_eur_per_mwh is not None
    assert gb_slot.system_price_eur_per_mwh < 0


@pytest.mark.asyncio
async def test_elexon_does_not_overwrite_existing_day_ahead_price():
    from api.adapters.elexon_bmrs import ElexonBMRSAdapter

    payload = {
        "data": [
            {
                "startTime": "2026-05-09T15:00:00Z",
                "systemSellPrice": 80.0,
                "systemBuyPrice": 120.0,
                "settlementPeriod": 33,
            }
        ]
    }
    slot_time = datetime(2026, 5, 9, 15, 0, tzinfo=timezone.utc)
    gb_slot = CandidateSlot(
        region="GB",
        start_time=slot_time,
        day_ahead_price_eur_per_mwh=50.0,
    )

    with patch(
        "api.adapters.elexon_bmrs.httpx.AsyncClient",
        new=_client_factory(_mock_response(payload)),
    ):
        adapter = ElexonBMRSAdapter(regions_map={"GB": {}})
        await adapter.hydrate([gb_slot])

    assert gb_slot.day_ahead_price_eur_per_mwh == 50.0
    assert gb_slot.system_price_eur_per_mwh is not None


@pytest.mark.asyncio
async def test_elexon_silent_skips_on_404():
    from api.adapters.elexon_bmrs import ElexonBMRSAdapter

    slot_time = datetime(2026, 5, 9, 15, 0, tzinfo=timezone.utc)
    gb_slot = CandidateSlot(region="GB", start_time=slot_time)

    with patch(
        "api.adapters.elexon_bmrs.httpx.AsyncClient",
        new=_client_factory(_http_error(404)),
    ):
        adapter = ElexonBMRSAdapter(regions_map={"GB": {}})
        await adapter.hydrate([gb_slot])

    assert gb_slot.system_price_eur_per_mwh is None
    assert gb_slot.is_negative_price is False


# ---------------------------------------------------------------------------
# Energy-Charts
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_energy_charts_populates_eu_zone_prices():
    from api.adapters.energy_charts import EnergyChartsAdapter

    # Pick two real on-the-hour epochs.
    t1 = datetime(2026, 5, 9, 15, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 5, 9, 16, 0, tzinfo=timezone.utc)
    payload = {
        "unix_seconds": [int(t1.timestamp()), int(t2.timestamp())],
        "price": [42.0, -5.0],
    }
    slot1 = CandidateSlot(region="DE", start_time=t1)
    slot2 = CandidateSlot(region="DE", start_time=t2)

    with patch(
        "api.adapters.energy_charts.httpx.AsyncClient",
        new=_client_factory(_mock_response(payload)),
    ):
        adapter = EnergyChartsAdapter(regions_map={"DE": {}})
        await adapter.hydrate([slot1, slot2])

    assert slot1.day_ahead_price_eur_per_mwh == 42.0
    assert slot1.is_negative_price is False
    # 42 > 5 so not "low" either
    assert slot1.is_low_price is False

    assert slot2.day_ahead_price_eur_per_mwh == -5.0
    assert slot2.is_negative_price is True
    assert slot2.is_low_price is True


@pytest.mark.asyncio
async def test_energy_charts_skips_unknown_region():
    from api.adapters.energy_charts import EnergyChartsAdapter

    t1 = datetime(2026, 5, 9, 15, 0, tzinfo=timezone.utc)
    payload = {
        "unix_seconds": [int(t1.timestamp())],
        "price": [42.0],
    }
    # GB is not in _BZN.
    gb_slot = CandidateSlot(region="GB", start_time=t1)

    with patch(
        "api.adapters.energy_charts.httpx.AsyncClient",
        new=_client_factory(_mock_response(payload)),
    ):
        adapter = EnergyChartsAdapter(regions_map={"GB": {}})
        await adapter.hydrate([gb_slot])

    assert gb_slot.day_ahead_price_eur_per_mwh == 0.0
    assert gb_slot.is_negative_price is False


@pytest.mark.asyncio
async def test_energy_charts_silent_skips_on_http_error():
    from api.adapters.energy_charts import EnergyChartsAdapter

    t1 = datetime(2026, 5, 9, 15, 0, tzinfo=timezone.utc)
    de_slot = CandidateSlot(region="DE", start_time=t1)

    with patch(
        "api.adapters.energy_charts.httpx.AsyncClient",
        new=_client_factory(_http_error(500)),
    ):
        adapter = EnergyChartsAdapter(regions_map={"DE": {}})
        await adapter.hydrate([de_slot])

    assert de_slot.day_ahead_price_eur_per_mwh == 0.0
    assert de_slot.is_negative_price is False


# ---------------------------------------------------------------------------
# Energinet
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_energinet_populates_dk1_with_forecast():
    """Energinet adapter calls actual first, then forecast (per the source).
    We feed an empty actual response and a populated forecast response so the
    forecast value lands on a slot whose hour is at-or-after now (the adapter
    keys the merge by ``hk < now_hour`` to choose actual vs forecast)."""
    from api.adapters.energinet import EnerginetAdapter

    # Use the current floor-hour so the adapter's "at or after now" branch
    # picks the forecast map.
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    forecast_payload = {
        "records": [
            {
                "Minutes5UTC": now.strftime("%Y-%m-%dT%H:%M:%S"),
                "CO2EmissionProg": 120.0,
                "PriceArea": "DK1",
            },
            {
                "Minutes5UTC": (now.replace(minute=5)).strftime("%Y-%m-%dT%H:%M:%S"),
                "CO2EmissionProg": 140.0,
                "PriceArea": "DK1",
            },
        ]
    }
    actual_payload = {"records": []}

    # Adapter calls actual FIRST then forecast (see hydrate() loop).
    responses = [
        _mock_response(actual_payload),
        _mock_response(forecast_payload),
    ]

    slot = CandidateSlot(region="DK1", start_time=now)

    with patch(
        "api.adapters.energinet.httpx.AsyncClient",
        new=_client_factory(responses),
    ):
        adapter = EnerginetAdapter(regions_map={"DK1": {}})
        await adapter.hydrate([slot])

    assert slot.intensity_g_per_kwh == pytest.approx(130.0)
    assert slot.intensity_source == "energinet"


@pytest.mark.asyncio
async def test_energinet_only_mutates_dk1():
    from api.adapters.energinet import EnerginetAdapter

    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    forecast_payload = {
        "records": [
            {
                "Minutes5UTC": now.strftime("%Y-%m-%dT%H:%M:%S"),
                "CO2EmissionProg": 120.0,
                "PriceArea": "DK1",
            }
        ]
    }
    actual_payload = {"records": []}
    responses = [_mock_response(actual_payload), _mock_response(forecast_payload)]

    de_slot = CandidateSlot(region="DE", start_time=now, intensity_source="pending")
    dk_slot = CandidateSlot(region="DK1", start_time=now)

    with patch(
        "api.adapters.energinet.httpx.AsyncClient",
        new=_client_factory(responses),
    ):
        adapter = EnerginetAdapter(regions_map={"DK1": {}, "DE": {}})
        await adapter.hydrate([de_slot, dk_slot])

    assert dk_slot.intensity_source == "energinet"
    assert dk_slot.intensity_g_per_kwh == 120.0
    assert de_slot.intensity_source == "pending"
    assert de_slot.intensity_g_per_kwh == 0.0


@pytest.mark.asyncio
async def test_energinet_silent_skips_on_error():
    from api.adapters.energinet import EnerginetAdapter

    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    dk_slot = CandidateSlot(region="DK1", start_time=now)

    # Both actual + forecast fetches raise.
    responses = [_http_error(500), _http_error(500)]

    with patch(
        "api.adapters.energinet.httpx.AsyncClient",
        new=_client_factory(responses),
    ):
        adapter = EnerginetAdapter(regions_map={"DK1": {}})
        await adapter.hydrate([dk_slot])

    assert dk_slot.intensity_source == "pending"
    assert dk_slot.intensity_g_per_kwh == 0.0


# ---------------------------------------------------------------------------
# RTE éCO2mix
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_rte_populates_fr_with_taux_co2_and_generation():
    from api.adapters.rte_france import RTEFranceAdapter

    payload = {
        "total_count": 1,
        "results": [
            {
                "date_heure": "2026-05-09T15:00:00+00:00",
                "taux_co2": 25,
                "eolien": 5000,
                "solaire": 8000,
                "nucleaire": 30000,
                "gaz": 2000,
                "charbon": 0,
                "fioul": 100,
                "hydraulique": 4000,
                "bioenergies": 500,
                "pompage": -200,
                "consommation": None,
            }
        ],
    }
    # Adapter paginates twice; second page should be empty so it stops.
    responses = [_mock_response(payload), _mock_response({"results": []})]
    slot_time = datetime(2026, 5, 9, 15, 0, tzinfo=timezone.utc)
    fr_slot = CandidateSlot(region="FR", start_time=slot_time)

    with patch(
        "api.adapters.rte_france.httpx.AsyncClient",
        new=_client_factory(responses),
    ):
        adapter = RTEFranceAdapter(regions_map={"FR": {}})
        await adapter.hydrate([fr_slot])

    assert fr_slot.intensity_g_per_kwh == 25.0
    assert fr_slot.intensity_source == "rte_eco2mix"
    assert fr_slot.wind_mw == 5000.0
    assert fr_slot.solar_mw == 8000.0
    assert fr_slot.nuclear_mw == 30000.0
    assert fr_slot.fossil_mw == 2100.0  # gaz + charbon + fioul = 2000 + 0 + 100


@pytest.mark.asyncio
async def test_rte_skips_off_hour_entries():
    from api.adapters.rte_france import RTEFranceAdapter

    payload = {
        "total_count": 1,
        "results": [
            {
                "date_heure": "2026-05-09T15:15:00+00:00",
                "taux_co2": 25,
                "eolien": 5000,
                "solaire": 8000,
                "nucleaire": 30000,
                "gaz": 2000,
                "charbon": 0,
                "fioul": 100,
            }
        ],
    }
    responses = [_mock_response(payload), _mock_response({"results": []})]
    slot_time = datetime(2026, 5, 9, 15, 0, tzinfo=timezone.utc)
    fr_slot = CandidateSlot(region="FR", start_time=slot_time)

    with patch(
        "api.adapters.rte_france.httpx.AsyncClient",
        new=_client_factory(responses),
    ):
        adapter = RTEFranceAdapter(regions_map={"FR": {}})
        await adapter.hydrate([fr_slot])

    assert fr_slot.intensity_g_per_kwh == 0.0
    assert fr_slot.intensity_source == "pending"
    assert fr_slot.wind_mw == 0.0


@pytest.mark.asyncio
async def test_rte_silent_skips_on_error():
    from api.adapters.rte_france import RTEFranceAdapter

    slot_time = datetime(2026, 5, 9, 15, 0, tzinfo=timezone.utc)
    fr_slot = CandidateSlot(region="FR", start_time=slot_time)

    with patch(
        "api.adapters.rte_france.httpx.AsyncClient",
        new=_client_factory(_http_error(500)),
    ):
        adapter = RTEFranceAdapter(regions_map={"FR": {}})
        await adapter.hydrate([fr_slot])

    assert fr_slot.intensity_g_per_kwh == 0.0
    assert fr_slot.intensity_source == "pending"


# ---------------------------------------------------------------------------
# REE Spain
# ---------------------------------------------------------------------------

def _ree_payload_for(now_hour: datetime, value: float = 1000.0) -> dict:
    """Build a minimal REE payload with one Wind entry, hour-aligned to UTC."""
    iso = now_hour.strftime("%Y-%m-%dT%H:%M:%S.000+00:00")
    return {
        "included": [
            {
                "type": "Wind",
                "attributes": {
                    "title": "Wind",
                    "values": [
                        {"value": value, "datetime": iso},
                    ],
                },
            }
        ]
    }


@pytest.mark.asyncio
async def test_ree_handles_400_and_falls_back():
    from api.adapters.ree_spain import REEAdapter

    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    # First call: HTTP 400 (causes hourly attempt to fail).
    # Second call: daily fallback succeeds with a daily-broadcast Wind entry
    # whose UTC date matches "today", so it propagates to every hour-of-day.
    day_iso = now.replace(hour=0, minute=0, second=0, microsecond=0).strftime(
        "%Y-%m-%dT%H:%M:%S.000+00:00"
    )
    daily_payload = {
        "included": [
            {
                "type": "Wind",
                "attributes": {
                    "title": "Wind",
                    "values": [{"value": 1000.0, "datetime": day_iso}],
                },
            }
        ]
    }
    responses = [_http_error(400), _mock_response(daily_payload)]

    es_slot = CandidateSlot(region="ES", start_time=now)

    with patch(
        "api.adapters.ree_spain.httpx.AsyncClient",
        new=_client_factory(responses),
    ):
        adapter = REEAdapter(regions_map={"ES": {}})
        await adapter.hydrate([es_slot])

    # Wind should have been populated by the daily broadcast.
    assert es_slot.wind_mw == 1000.0
    assert es_slot.total_generation_mw == 1000.0


@pytest.mark.asyncio
async def test_ree_silent_skips_when_both_attempts_fail():
    from api.adapters.ree_spain import REEAdapter

    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    es_slot = CandidateSlot(region="ES", start_time=now)

    responses = [_http_error(400), _http_error(500)]

    with patch(
        "api.adapters.ree_spain.httpx.AsyncClient",
        new=_client_factory(responses),
    ):
        adapter = REEAdapter(regions_map={"ES": {}})
        await adapter.hydrate([es_slot])

    assert es_slot.wind_mw == 0.0
    assert es_slot.total_generation_mw == 0.0


@pytest.mark.asyncio
async def test_ree_only_mutates_es_slots():
    from api.adapters.ree_spain import REEAdapter

    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    payload = _ree_payload_for(now, value=1000.0)
    # Hourly attempt succeeds, no fallback needed.
    responses = [_mock_response(payload)]

    de_slot = CandidateSlot(region="DE", start_time=now)
    es_slot = CandidateSlot(region="ES", start_time=now)

    with patch(
        "api.adapters.ree_spain.httpx.AsyncClient",
        new=_client_factory(responses),
    ):
        adapter = REEAdapter(regions_map={"ES": {}, "DE": {}})
        await adapter.hydrate([de_slot, es_slot])

    assert es_slot.wind_mw == 1000.0
    assert de_slot.wind_mw == 0.0
    assert de_slot.total_generation_mw == 0.0


# ---------------------------------------------------------------------------
# SMARD
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_smard_populates_de_subregion_intensity():
    from api.adapters.smard import SMARDAdapter, _TSO_ZONES

    # Build a series timestamp that does NOT match the slot's hour, so the
    # adapter takes the broadcast-fallback branch and assigns the same value
    # to every TSO zone.
    series_ts_ms = 1746800000000  # 2025-05-09T... (doesn't matter; broadcast)
    index_payload = {"timestamps": [series_ts_ms]}
    series_payload = {"series": [[series_ts_ms, 12345.0]]}

    # SMARD calls index first, then series.
    responses = [_mock_response(index_payload), _mock_response(series_payload)]

    # Use a slot at a time that does NOT match the series timestamp, so the
    # adapter takes the snapshot-broadcast path.
    slot_time = datetime(2030, 1, 1, 0, 0, tzinfo=timezone.utc)
    de_slot = CandidateSlot(region="DE", start_time=slot_time)

    with patch(
        "api.adapters.smard.httpx.AsyncClient",
        new=_client_factory(responses),
    ):
        adapter = SMARDAdapter(regions_map={"DE": {}})
        await adapter.hydrate([de_slot])

    assert set(de_slot.subregion_intensity.keys()) == set(_TSO_ZONES)
    for zone in _TSO_ZONES:
        assert de_slot.subregion_intensity[zone] == 12345.0


@pytest.mark.asyncio
async def test_smard_silent_skips_on_error():
    from api.adapters.smard import SMARDAdapter

    slot_time = datetime(2026, 5, 9, 15, 0, tzinfo=timezone.utc)
    de_slot = CandidateSlot(region="DE", start_time=slot_time)

    # Index fetch raises.
    with patch(
        "api.adapters.smard.httpx.AsyncClient",
        new=_client_factory(_http_error(500)),
    ):
        adapter = SMARDAdapter(regions_map={"DE": {}})
        await adapter.hydrate([de_slot])

    assert de_slot.subregion_intensity == {}


@pytest.mark.asyncio
async def test_smard_only_mutates_de_slots():
    from api.adapters.smard import SMARDAdapter

    series_ts_ms = 1746800000000
    index_payload = {"timestamps": [series_ts_ms]}
    series_payload = {"series": [[series_ts_ms, 12345.0]]}
    responses = [_mock_response(index_payload), _mock_response(series_payload)]

    slot_time = datetime(2030, 1, 1, 0, 0, tzinfo=timezone.utc)
    de_slot = CandidateSlot(region="DE", start_time=slot_time)
    fr_slot = CandidateSlot(region="FR", start_time=slot_time)

    with patch(
        "api.adapters.smard.httpx.AsyncClient",
        new=_client_factory(responses),
    ):
        adapter = SMARDAdapter(regions_map={"DE": {}, "FR": {}})
        await adapter.hydrate([de_slot, fr_slot])

    assert de_slot.subregion_intensity != {}
    assert fr_slot.subregion_intensity == {}


# ---------------------------------------------------------------------------
# Climate TRACE
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_climate_trace_silent_skips_on_404():
    from api.adapters.climate_trace import ClimateTRACEAdapter

    slot_time = datetime(2026, 5, 9, 15, 0, tzinfo=timezone.utc)
    de_slot = CandidateSlot(region="DE", start_time=slot_time)

    with patch(
        "api.adapters.climate_trace.httpx.AsyncClient",
        new=_client_factory(_http_error(404)),
    ):
        adapter = ClimateTRACEAdapter(regions_map={"DE": {}})
        await adapter.hydrate([de_slot])

    assert de_slot.regional_emissions_inventory_mt is None


@pytest.mark.asyncio
async def test_climate_trace_populates_when_payload_valid():
    from api.adapters.climate_trace import ClimateTRACEAdapter

    payload = [
        {
            "year": 2024,
            "sector": "electricity-generation",
            "emissions": 250_000_000,  # tonnes
        }
    ]
    slot_time = datetime(2026, 5, 9, 15, 0, tzinfo=timezone.utc)
    de_slot = CandidateSlot(region="DE", start_time=slot_time)

    with patch(
        "api.adapters.climate_trace.httpx.AsyncClient",
        new=_client_factory(_mock_response(payload)),
    ):
        adapter = ClimateTRACEAdapter(regions_map={"DE": {}})
        await adapter.hydrate([de_slot])

    # 250,000,000 tonnes / 1,000,000 = 250 Mt
    assert de_slot.regional_emissions_inventory_mt == pytest.approx(250.0)
