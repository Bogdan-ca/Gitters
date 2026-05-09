"""OpenWeatherMap weather adapter (spec §4.6 backup).

Backup to Open-Meteo using the free 5-day / 3-hour forecast endpoint. The
OneCall 3.0 hourly endpoint is paywalled, so we live with 3-hour spacing
and apply each entry's values to all slots whose hour falls in the
[entry.dt, entry.dt+3h) window. Solar irradiance is paywalled too, so we
only fill ``wind_speed_ms`` and ``cloud_cover_pct``. Silent skip when the
API key is unset or the request fails.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import Any

import httpx

from api.adapters import cache
from api.adapters.base import regions
from api.contracts import CandidateSlot

log = logging.getLogger("greenshift.adapter.openweathermap")

OWM_BASE = "https://api.openweathermap.org/data/2.5/forecast"
_TTL = 3600
_WIND_STRONG_MS = 8.0
_CLOUD_CLEAR_PCT = 30
_BUCKET_SECONDS = 3 * 3600  # 3-hour spacing on the free tier


async def _fetch(lat: float, lng: float, key: str) -> dict[str, Any]:
    params = {
        "lat": lat,
        "lon": lng,
        "appid": key,
        "units": "metric",  # wind in m/s by default with metric
    }
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.get(OWM_BASE, params=params)
    r.raise_for_status()
    return r.json()


async def _get_forecast(region: str, lat: float, lng: float, key: str) -> dict[str, Any]:
    return await cache.cached_fetch(
        f"openweathermap:{region}", _TTL, lambda: _fetch(lat, lng, key)
    )


def _narrate(wind_ms: float | None, cloud_pct: float | None, hour: int) -> str:
    bits: list[str] = []
    if wind_ms is not None and wind_ms > _WIND_STRONG_MS:
        bits.append("strong wind")
    if cloud_pct is not None and cloud_pct < _CLOUD_CLEAR_PCT and 8 <= hour <= 18:
        bits.append("clear sky during daylight")
    return ", ".join(bits)


def _slot_lookup_key(start_time: datetime) -> int:
    """OWM forecast entries carry ``dt`` (unix seconds) at 3-hour spacing.
    We return the slot's hour-floor epoch; the index maps every covered
    hour in [dt, dt+3h) to that bucket entry."""
    dt = start_time.astimezone(timezone.utc) if start_time.tzinfo else start_time
    floored = dt.replace(minute=0, second=0, microsecond=0, tzinfo=timezone.utc)
    return int(floored.timestamp())


def _index_hours(payload: dict[str, Any]) -> dict[int, dict[str, Any]]:
    """Map every hour-floor epoch covered by a forecast entry to that entry."""
    out: dict[int, dict[str, Any]] = {}
    for entry in payload.get("list", []) or []:
        dt = entry.get("dt")
        if dt is None:
            continue
        try:
            dt_int = int(dt)
        except (TypeError, ValueError):
            continue
        bucket_start = dt_int - (dt_int % 3600)
        # Cover every hour in the 3-hour window [dt, dt+3h).
        for offset in range(0, _BUCKET_SECONDS, 3600):
            out[bucket_start + offset] = entry
    return out


class OpenWeatherMapAdapter:
    name = "openweathermap"

    def __init__(self, regions_map: dict[str, dict] | None = None) -> None:
        self.regions = regions_map or regions()

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        key = os.getenv("OPENWEATHERMAP_API_KEY")
        if not key:
            return slots

        try:
            zones = {s.region for s in slots if s.region in self.regions}
            forecasts: dict[str, dict[str, Any]] = {}
            for region in zones:
                cfg = self.regions[region]
                try:
                    forecasts[region] = await _get_forecast(
                        region, cfg["lat"], cfg["lng"], key
                    )
                except Exception as exc:
                    log.warning("openweathermap fetch failed for %s: %s", region, exc)
                    forecasts[region] = {}

            indexed: dict[str, dict[int, dict[str, Any]]] = {
                region: _index_hours(payload) for region, payload in forecasts.items()
            }

            for s in slots:
                hours = indexed.get(s.region) or {}
                if not hours:
                    continue
                entry = hours.get(_slot_lookup_key(s.start_time))
                if entry is None:
                    continue

                filled = False

                if s.wind_speed_ms is None:
                    wind = entry.get("wind") or {}
                    raw = wind.get("speed")
                    if raw is not None:
                        try:
                            # units=metric → m/s already
                            s.wind_speed_ms = float(raw)
                            filled = True
                        except (TypeError, ValueError):
                            pass

                if s.cloud_cover_pct is None:
                    clouds = entry.get("clouds") or {}
                    raw = clouds.get("all")
                    if raw is not None:
                        try:
                            s.cloud_cover_pct = float(raw)
                            filled = True
                        except (TypeError, ValueError):
                            pass

                if filled and not s.weather_source:
                    s.weather_source = "openweathermap"

                if not s.weather_narrative:
                    hour_utc = (
                        s.start_time.astimezone(timezone.utc)
                        if s.start_time.tzinfo
                        else s.start_time
                    ).hour
                    narrative = _narrate(s.wind_speed_ms, s.cloud_cover_pct, hour_utc)
                    if narrative:
                        s.weather_narrative = narrative
        except Exception as exc:  # hydrate must NEVER raise
            log.warning("openweathermap hydrate aborted: %s", exc)

        return slots
