"""NASA POWER (Prediction Of Worldwide Energy Resources) weather adapter.

Owner: NASA Langley Research Center — the POWER project provides free,
open-data solar and meteorological time series derived from NASA's Earth
observation satellites and MERRA-2 reanalysis. Attribution required, no
API key needed.

Endpoint:
    GET https://power.larc.nasa.gov/api/temporal/hourly/point
        ?parameters=ALLSKY_SFC_SW_DWN,WS10M,CLOUD_AMT
        &start=YYYYMMDD&end=YYYYMMDD
        &latitude={lat}&longitude={lng}
        &community=RE&format=JSON

Fields populated (any region, only when currently None):
    solar_ghi_w_m2  ← ALLSKY_SFC_SW_DWN  (W/m², shortwave global horizontal)
    wind_speed_ms   ← WS10M              (m/s at 10m)
    cloud_cover_pct ← CLOUD_AMT          (%)
    weather_source  ← "nasa_power" (only if previously empty AND we filled
                                    at least one field above)

NASA POWER is historical-only and lags real-time by a few days. To still be
useful for a 48-hour forward horizon we:
    - Fetch the past 7 days of hourly data per region.
    - For slots in that historical window: use the actual observed value.
    - For slots in the future (no NASA data yet): look up the same
      hour-of-day from the past 7 days and use the *median* across those
      seven samples as a "climatological backup". The agent narrates this
      as "typical for this hour-of-day in this region", and downstream
      weather adapters (Open-Meteo, Visual Crossing, OpenWeatherMap,
      Tomorrow.io) override whenever they have a fresher number.

Sentinel handling: NASA POWER flags missing samples as ``-999.0``. We
treat those as None and skip them in both the historical lookup and the
median computation.

Failure mode: silent-skip on any HTTP / parsing error. Logger
``greenshift.adapter.nasa_power``.
"""
from __future__ import annotations

import logging
import statistics
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from api.adapters import cache
from api.adapters.base import regions
from api.contracts import CandidateSlot

log = logging.getLogger("greenshift.adapter.nasa_power")

NASA_POWER_BASE = "https://power.larc.nasa.gov/api/temporal/hourly/point"
_TTL = 86400          # NASA POWER updates daily.
_HISTORY_DAYS = 7
_SENTINEL = -999.0
_PARAMS = "ALLSKY_SFC_SW_DWN,WS10M,CLOUD_AMT"


def _is_real(v: Any) -> bool:
    if v is None:
        return False
    try:
        f = float(v)
    except (TypeError, ValueError):
        return False
    return f != _SENTINEL


def _hour_key_utc(dt: datetime) -> str:
    """Match NASA POWER's ``YYYYMMDDHH`` hour-key format (UTC)."""
    base = dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    base = base.replace(minute=0, second=0, microsecond=0)
    return base.strftime("%Y%m%d%H")


async def _fetch(lat: float, lng: float) -> dict[str, Any]:
    today = datetime.now(timezone.utc).date()
    start = today - timedelta(days=_HISTORY_DAYS)
    # NASA POWER's "end" is inclusive — we ask through yesterday to avoid
    # the partial-day-of-data quirk on the leading edge.
    end = today - timedelta(days=1)
    params = {
        "parameters": _PARAMS,
        "start": start.strftime("%Y%m%d"),
        "end": end.strftime("%Y%m%d"),
        "latitude": lat,
        "longitude": lng,
        "community": "RE",
        "format": "JSON",
    }
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.get(NASA_POWER_BASE, params=params)
    r.raise_for_status()
    return r.json()


async def _get_payload(region: str, lat: float, lng: float) -> dict[str, Any]:
    return await cache.cached_fetch(
        f"nasa_power:{region}:hourly", _TTL, lambda: _fetch(lat, lng)
    )


def _hour_of_day_median(series: dict[str, Any], hour_of_day: int) -> float | None:
    """Median of all real samples whose hour matches ``hour_of_day``.

    Used as a climatological backup when the slot is in the future and
    has no actual NASA POWER value.
    """
    suffix = f"{hour_of_day:02d}"
    samples: list[float] = []
    for k, v in series.items():
        if not k.endswith(suffix):
            continue
        if _is_real(v):
            samples.append(float(v))
    if not samples:
        return None
    return float(statistics.median(samples))


def _lookup(series: dict[str, Any], slot_dt: datetime) -> float | None:
    """Real value if available, else hour-of-day median, else None."""
    if not series:
        return None
    key = _hour_key_utc(slot_dt)
    raw = series.get(key)
    if _is_real(raw):
        return float(raw)
    hour = (slot_dt.astimezone(timezone.utc) if slot_dt.tzinfo else slot_dt).hour
    return _hour_of_day_median(series, hour)


class NASAPowerAdapter:
    name = "nasa_power"

    def __init__(self, regions_map: dict[str, dict] | None = None) -> None:
        self.regions = regions_map or regions()

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        zones = {s.region for s in slots if s.region in self.regions}
        payloads: dict[str, dict[str, Any]] = {}
        for region in zones:
            cfg = self.regions[region]
            try:
                payloads[region] = await _get_payload(region, cfg["lat"], cfg["lng"])
            except Exception as exc:
                log.warning("nasa_power fetch failed for %s: %s", region, exc)
                payloads[region] = {}

        for s in slots:
            payload = payloads.get(s.region) or {}
            params = ((payload.get("properties") or {}).get("parameter")) or {}
            ghi_series = params.get("ALLSKY_SFC_SW_DWN") or {}
            wind_series = params.get("WS10M") or {}
            cloud_series = params.get("CLOUD_AMT") or {}

            filled_any = False

            if s.solar_ghi_w_m2 is None:
                ghi = _lookup(ghi_series, s.start_time)
                if ghi is not None:
                    s.solar_ghi_w_m2 = ghi
                    filled_any = True

            if s.wind_speed_ms is None:
                wind = _lookup(wind_series, s.start_time)
                if wind is not None:
                    s.wind_speed_ms = wind
                    filled_any = True

            if s.cloud_cover_pct is None:
                cloud = _lookup(cloud_series, s.start_time)
                if cloud is not None:
                    s.cloud_cover_pct = cloud
                    filled_any = True

            if filled_any and not s.weather_source:
                s.weather_source = "nasa_power"

        return slots
