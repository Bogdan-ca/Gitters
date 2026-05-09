"""Unit tests for weather adapters.

Each adapter is exercised in isolation with mocked HTTP. ``cache.cached_fetch``
is patched out at the module under test so we never hit the SQLite cache layer.
"""
from __future__ import annotations

import asyncio
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from api.contracts import CandidateSlot


# --- helpers ----------------------------------------------------------------

def _mock_response(json_data, status_code=200):
    resp = MagicMock()
    resp.json = MagicMock(return_value=json_data)
    resp.status_code = status_code
    resp.raise_for_status = MagicMock()
    return resp


class _MockAsyncClient:
    """Stand-in for ``httpx.AsyncClient`` used as an async context manager."""

    def __init__(self, responses, raise_on=None):
        self._responses = responses if isinstance(responses, list) else [responses]
        self._idx = 0
        self._raise_on = raise_on

    def __call__(self, *args, **kwargs):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def _maybe_raise(self):
        if isinstance(self._raise_on, int) and self._idx == self._raise_on:
            self._idx += 1
            import httpx
            raise httpx.HTTPError("test error")

    async def get(self, *args, **kwargs):
        await self._maybe_raise()
        r = self._responses[min(self._idx, len(self._responses) - 1)]
        self._idx += 1
        return r

    async def post(self, *args, **kwargs):
        await self._maybe_raise()
        r = self._responses[min(self._idx, len(self._responses) - 1)]
        self._idx += 1
        return r


def _make_client_factory(responses, raise_on=None):
    client = _MockAsyncClient(responses, raise_on=raise_on)

    def factory(*args, **kwargs):
        return client

    return factory


def _slot(region: str = "DE", start_time: datetime | None = None) -> CandidateSlot:
    return CandidateSlot(
        region=region,
        start_time=start_time
        or datetime(2026, 5, 9, 15, 0, tzinfo=timezone.utc),
    )


# --- autouse: bypass the SQLite cache so adapters call the real fetcher -----

@pytest.fixture(autouse=True)
def _bypass_cache(monkeypatch):
    async def passthrough(key, ttl, fetcher):
        return await fetcher()

    from api.adapters import cache as cache_mod
    monkeypatch.setattr(cache_mod, "cached_fetch", passthrough)


def _run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# Open-Meteo (api/adapters/weather.py)
# ---------------------------------------------------------------------------

def test_openmeteo_populates_wind_and_cloud():
    from api.adapters.weather import OpenMeteoAdapter

    payload = {
        "hourly": {
            "time": ["2026-05-09T15:00", "2026-05-09T16:00"],
            "wind_speed_10m": [5.5, 6.0],
            "cloud_cover": [20, 30],
        }
    }
    factory = _make_client_factory(_mock_response(payload))
    slot = _slot("DE", datetime(2026, 5, 9, 15, 0, tzinfo=timezone.utc))

    with patch("api.adapters.weather.httpx.AsyncClient", factory):
        _run(OpenMeteoAdapter().hydrate([slot]))

    assert slot.wind_speed_ms == 5.5
    assert slot.cloud_cover_pct == 20


def test_openmeteo_narrative_strong_wind():
    from api.adapters.weather import OpenMeteoAdapter

    payload = {
        "hourly": {
            "time": ["2026-05-09T15:00"],
            "wind_speed_10m": [12.0],
            "cloud_cover": [80],
        }
    }
    factory = _make_client_factory(_mock_response(payload))
    slot = _slot("DE", datetime(2026, 5, 9, 15, 0, tzinfo=timezone.utc))

    with patch("api.adapters.weather.httpx.AsyncClient", factory):
        _run(OpenMeteoAdapter().hydrate([slot]))

    assert "strong wind" in slot.weather_narrative


def test_openmeteo_silent_skips_on_error():
    from api.adapters.weather import OpenMeteoAdapter

    factory = _make_client_factory(_mock_response({}), raise_on=0)
    slot = _slot("DE", datetime(2026, 5, 9, 15, 0, tzinfo=timezone.utc))

    with patch("api.adapters.weather.httpx.AsyncClient", factory):
        _run(OpenMeteoAdapter().hydrate([slot]))

    assert slot.wind_speed_ms is None
    assert slot.cloud_cover_pct is None


# ---------------------------------------------------------------------------
# Visual Crossing (api/adapters/visual_crossing.py)
# ---------------------------------------------------------------------------

def test_visual_crossing_skips_when_key_unset(monkeypatch):
    from api.adapters.visual_crossing import VisualCrossingAdapter

    monkeypatch.delenv("VISUALCROSSING_API_KEY", raising=False)
    factory = _make_client_factory(_mock_response({}), raise_on=0)
    slot = _slot("DE")

    with patch("api.adapters.visual_crossing.httpx.AsyncClient", factory):
        _run(VisualCrossingAdapter().hydrate([slot]))

    assert slot.wind_speed_ms is None
    assert slot.solar_ghi_w_m2 is None


def test_visual_crossing_converts_kph_to_ms(monkeypatch):
    from api.adapters.visual_crossing import VisualCrossingAdapter

    monkeypatch.setenv("VISUALCROSSING_API_KEY", "test")
    target = datetime(2026, 5, 9, 15, 0, tzinfo=timezone.utc)
    epoch = int(target.timestamp())
    payload = {
        "days": [
            {
                "hours": [
                    {
                        "datetimeEpoch": epoch,
                        "windspeed": 18.0,
                        "cloudcover": 50.0,
                        "solarradiation": 600.0,
                    }
                ]
            }
        ]
    }
    factory = _make_client_factory(_mock_response(payload))
    slot = _slot("DE", target)

    with patch("api.adapters.visual_crossing.httpx.AsyncClient", factory):
        _run(VisualCrossingAdapter().hydrate([slot]))

    assert slot.wind_speed_ms == pytest.approx(18.0 / 3.6)
    assert slot.solar_ghi_w_m2 == pytest.approx(600.0)
    assert slot.cloud_cover_pct == pytest.approx(50.0)


def test_visual_crossing_does_not_overwrite_open_meteo(monkeypatch):
    from api.adapters.visual_crossing import VisualCrossingAdapter

    monkeypatch.setenv("VISUALCROSSING_API_KEY", "test")
    target = datetime(2026, 5, 9, 15, 0, tzinfo=timezone.utc)
    epoch = int(target.timestamp())
    payload = {
        "days": [
            {
                "hours": [
                    {
                        "datetimeEpoch": epoch,
                        "windspeed": 18.0,
                        "cloudcover": 50.0,
                        "solarradiation": 600.0,
                    }
                ]
            }
        ]
    }
    factory = _make_client_factory(_mock_response(payload))
    slot = _slot("DE", target)
    slot.wind_speed_ms = 7.0

    with patch("api.adapters.visual_crossing.httpx.AsyncClient", factory):
        _run(VisualCrossingAdapter().hydrate([slot]))

    assert slot.wind_speed_ms == 7.0


# ---------------------------------------------------------------------------
# OpenWeatherMap (api/adapters/openweathermap.py)
# ---------------------------------------------------------------------------

def test_owm_skips_when_key_unset(monkeypatch):
    from api.adapters.openweathermap import OpenWeatherMapAdapter

    monkeypatch.delenv("OPENWEATHERMAP_API_KEY", raising=False)
    factory = _make_client_factory(_mock_response({}), raise_on=0)
    slot = _slot("DE")

    with patch("api.adapters.openweathermap.httpx.AsyncClient", factory):
        _run(OpenWeatherMapAdapter().hydrate([slot]))

    assert slot.wind_speed_ms is None
    assert slot.cloud_cover_pct is None


def test_owm_buckets_3hour_entries(monkeypatch):
    from api.adapters.openweathermap import OpenWeatherMapAdapter

    monkeypatch.setenv("OPENWEATHERMAP_API_KEY", "test")
    bucket_start = datetime(2026, 5, 9, 15, 0, tzinfo=timezone.utc)
    epoch = int(bucket_start.timestamp())
    payload = {
        "list": [
            {
                "dt": epoch,
                "wind": {"speed": 4.2},
                "clouds": {"all": 75},
            }
        ]
    }
    factory = _make_client_factory(_mock_response(payload))
    s_15 = _slot("DE", datetime(2026, 5, 9, 15, 0, tzinfo=timezone.utc))
    s_17 = _slot("DE", datetime(2026, 5, 9, 17, 0, tzinfo=timezone.utc))

    with patch("api.adapters.openweathermap.httpx.AsyncClient", factory):
        _run(OpenWeatherMapAdapter().hydrate([s_15, s_17]))

    assert s_15.wind_speed_ms == pytest.approx(4.2)
    assert s_15.cloud_cover_pct == pytest.approx(75)
    assert s_17.wind_speed_ms == pytest.approx(4.2)
    assert s_17.cloud_cover_pct == pytest.approx(75)


def test_owm_only_overwrites_when_field_is_none(monkeypatch):
    from api.adapters.openweathermap import OpenWeatherMapAdapter

    monkeypatch.setenv("OPENWEATHERMAP_API_KEY", "test")
    bucket_start = datetime(2026, 5, 9, 15, 0, tzinfo=timezone.utc)
    epoch = int(bucket_start.timestamp())
    payload = {
        "list": [
            {
                "dt": epoch,
                "wind": {"speed": 4.2},
                "clouds": {"all": 75},
            }
        ]
    }
    factory = _make_client_factory(_mock_response(payload))
    slot = _slot("DE", datetime(2026, 5, 9, 15, 0, tzinfo=timezone.utc))
    slot.wind_speed_ms = 9.9
    slot.cloud_cover_pct = 11.1

    with patch("api.adapters.openweathermap.httpx.AsyncClient", factory):
        _run(OpenWeatherMapAdapter().hydrate([slot]))

    assert slot.wind_speed_ms == 9.9
    assert slot.cloud_cover_pct == 11.1


# ---------------------------------------------------------------------------
# Tomorrow.io (api/adapters/tomorrowio.py)
# ---------------------------------------------------------------------------

def test_tomorrowio_skips_when_key_unset(monkeypatch):
    from api.adapters.tomorrowio import TomorrowIOAdapter

    monkeypatch.delenv("TOMORROWIO_API_KEY", raising=False)
    factory = _make_client_factory(_mock_response({}), raise_on=0)
    slot = _slot("DE")

    with patch("api.adapters.tomorrowio.httpx.AsyncClient", factory):
        _run(TomorrowIOAdapter().hydrate([slot]))

    assert slot.wind_speed_ms is None


def test_tomorrowio_buckets_hourly(monkeypatch):
    from api.adapters.tomorrowio import TomorrowIOAdapter

    monkeypatch.setenv("TOMORROWIO_API_KEY", "test")
    payload = {
        "data": {
            "timelines": [
                {
                    "intervals": [
                        {
                            "startTime": "2026-05-09T15:00:00Z",
                            "values": {"windSpeed": 3.0, "cloudCover": 10},
                        }
                    ]
                }
            ]
        }
    }
    factory = _make_client_factory(_mock_response(payload))
    slot = _slot("DE", datetime(2026, 5, 9, 15, 0, tzinfo=timezone.utc))

    with patch("api.adapters.tomorrowio.httpx.AsyncClient", factory):
        _run(TomorrowIOAdapter().hydrate([slot]))

    assert slot.wind_speed_ms == pytest.approx(3.0)
    assert slot.cloud_cover_pct == pytest.approx(10)


# ---------------------------------------------------------------------------
# NASA POWER (api/adapters/nasa_power.py)
# ---------------------------------------------------------------------------

def _nasa_payload(ghi_series=None, wind_series=None, cloud_series=None):
    """Build a NASA POWER properties.parameter payload."""
    return {
        "properties": {
            "parameter": {
                "ALLSKY_SFC_SW_DWN": ghi_series or {},
                "WS10M": wind_series or {},
                "CLOUD_AMT": cloud_series or {},
            }
        }
    }


def test_nasa_power_uses_actual_value_for_past_hour():
    from api.adapters.nasa_power import NASAPowerAdapter

    # Slot at 2026-05-08 00:00 UTC — corresponding NASA key "2026050800".
    slot_dt = datetime(2026, 5, 8, 0, 0, tzinfo=timezone.utc)
    payload = _nasa_payload(
        ghi_series={"2026050800": 150.0},
        wind_series={"2026050800": 3.5},
        cloud_series={"2026050800": 40},
    )
    factory = _make_client_factory(_mock_response(payload))
    slot = _slot("DE", slot_dt)

    with patch("api.adapters.nasa_power.httpx.AsyncClient", factory):
        _run(NASAPowerAdapter().hydrate([slot]))

    assert slot.solar_ghi_w_m2 == pytest.approx(150.0)
    assert slot.wind_speed_ms == pytest.approx(3.5)
    assert slot.cloud_cover_pct == pytest.approx(40)
    assert slot.weather_source == "nasa_power"


def test_nasa_power_filters_minus_999():
    from api.adapters.nasa_power import NASAPowerAdapter

    slot_dt = datetime(2026, 5, 8, 0, 0, tzinfo=timezone.utc)
    payload = _nasa_payload(
        ghi_series={"2026050800": -999.0},
        wind_series={"2026050800": -999.0},
        cloud_series={"2026050800": -999.0},
    )
    factory = _make_client_factory(_mock_response(payload))
    slot = _slot("DE", slot_dt)

    with patch("api.adapters.nasa_power.httpx.AsyncClient", factory):
        _run(NASAPowerAdapter().hydrate([slot]))

    assert slot.solar_ghi_w_m2 is None
    assert slot.wind_speed_ms is None
    assert slot.cloud_cover_pct is None


def test_nasa_power_uses_climatological_median_for_future_slot():
    from api.adapters.nasa_power import NASAPowerAdapter

    # Build 7 days of historical wind values at 14:00 UTC. Median of
    # [2.0, 4.0, 6.0, 3.0, 5.0, 8.0, 1.0] sorted = [1,2,3,4,5,6,8] → 4.0.
    wind_series = {}
    base = datetime(2026, 5, 1, 14, 0, tzinfo=timezone.utc)
    values = [2.0, 4.0, 6.0, 3.0, 5.0, 8.0, 1.0]
    for i, v in enumerate(values):
        key = (base + timedelta(days=i)).strftime("%Y%m%d%H")
        wind_series[key] = v

    payload = _nasa_payload(wind_series=wind_series)
    factory = _make_client_factory(_mock_response(payload))
    # Future slot at 14:00 tomorrow — no exact key exists.
    future_slot_dt = datetime(2030, 6, 1, 14, 0, tzinfo=timezone.utc)
    slot = _slot("DE", future_slot_dt)

    with patch("api.adapters.nasa_power.httpx.AsyncClient", factory):
        _run(NASAPowerAdapter().hydrate([slot]))

    assert slot.wind_speed_ms == pytest.approx(4.0)


def test_nasa_power_does_not_overwrite_existing_fields():
    from api.adapters.nasa_power import NASAPowerAdapter

    slot_dt = datetime(2026, 5, 8, 0, 0, tzinfo=timezone.utc)
    payload = _nasa_payload(wind_series={"2026050800": 3.5})
    factory = _make_client_factory(_mock_response(payload))
    slot = _slot("DE", slot_dt)
    slot.wind_speed_ms = 10.0

    with patch("api.adapters.nasa_power.httpx.AsyncClient", factory):
        _run(NASAPowerAdapter().hydrate([slot]))

    assert slot.wind_speed_ms == 10.0


def test_nasa_power_silent_skips_on_error():
    from api.adapters.nasa_power import NASAPowerAdapter

    factory = _make_client_factory(_mock_response({}), raise_on=0)
    slot = _slot("DE", datetime(2026, 5, 8, 0, 0, tzinfo=timezone.utc))

    with patch("api.adapters.nasa_power.httpx.AsyncClient", factory):
        _run(NASAPowerAdapter().hydrate([slot]))

    assert slot.wind_speed_ms is None
    assert slot.solar_ghi_w_m2 is None
    assert slot.cloud_cover_pct is None
