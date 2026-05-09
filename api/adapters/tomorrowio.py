"""Tomorrow.io weather adapter (spec §4.6 backup).

Third-tier backup to Open-Meteo and Visual Crossing. Free tier exposes
``windSpeed`` (m/s with units=metric) and ``cloudCover`` (%) at 1h
timesteps; solar irradiance is paywalled. Only fills weather fields that
are still None / "". Silent skip on missing API key or fetch failure.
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

log = logging.getLogger("greenshift.adapter.tomorrow_io")

TIO_BASE = "https://api.tomorrow.io/v4/timelines"
_TTL = 3600
_WIND_STRONG_MS = 8.0
_CLOUD_CLEAR_PCT = 30


async def _fetch(lat: float, lng: float, key: str) -> dict[str, Any]:
    params = {
        "location": f"{lat},{lng}",
        "fields": "windSpeed,cloudCover",
        "timesteps": "1h",
        "units": "metric",  # windSpeed in m/s
        "apikey": key,
    }
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.get(TIO_BASE, params=params)
    r.raise_for_status()
    return r.json()


async def _get_forecast(region: str, lat: float, lng: float, key: str) -> dict[str, Any]:
    return await cache.cached_fetch(
        f"tomorrowio:{region}", _TTL, lambda: _fetch(lat, lng, key)
    )


def _narrate(wind_ms: float | None, cloud_pct: float | None, hour: int) -> str:
    bits: list[str] = []
    if wind_ms is not None and wind_ms > _WIND_STRONG_MS:
        bits.append("strong wind")
    if cloud_pct is not None and cloud_pct < _CLOUD_CLEAR_PCT and 8 <= hour <= 18:
        bits.append("clear sky during daylight")
    return ", ".join(bits)


def _slot_lookup_key(start_time: datetime) -> str:
    """Tomorrow.io ``startTime`` is ISO-8601 (e.g. '2026-05-09T14:00:00Z').
    We key on the hour-floor in 'YYYY-MM-DDTHH' form, in UTC."""
    dt = start_time.astimezone(timezone.utc) if start_time.tzinfo else start_time
    return dt.strftime("%Y-%m-%dT%H")


def _parse_iso_hour(raw: str) -> str | None:
    """Parse an ISO-8601 timestamp into a 'YYYY-MM-DDTHH' UTC bucket key."""
    try:
        # Tomorrow.io emits trailing 'Z' — fromisoformat doesn't accept it pre-3.11
        # in some envs, so normalize.
        normalized = raw.replace("Z", "+00:00")
        dt = datetime.fromisoformat(normalized)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H")


def _index_hours(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Map 'YYYY-MM-DDTHH' UTC bucket keys to each interval's ``values``."""
    out: dict[str, dict[str, Any]] = {}
    data = payload.get("data") or {}
    timelines = data.get("timelines") or []
    for tl in timelines:
        for interval in tl.get("intervals", []) or []:
            start = interval.get("startTime")
            if not isinstance(start, str):
                continue
            bucket = _parse_iso_hour(start)
            if bucket is None:
                continue
            values = interval.get("values") or {}
            out[bucket] = values
    return out


class TomorrowIOAdapter:
    name = "tomorrow_io"

    def __init__(self, regions_map: dict[str, dict] | None = None) -> None:
        self.regions = regions_map or regions()

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        key = os.getenv("TOMORROWIO_API_KEY")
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
                    log.warning("tomorrow.io fetch failed for %s: %s", region, exc)
                    forecasts[region] = {}

            indexed: dict[str, dict[str, dict[str, Any]]] = {
                region: _index_hours(payload) for region, payload in forecasts.items()
            }

            for s in slots:
                hours = indexed.get(s.region) or {}
                if not hours:
                    continue
                values = hours.get(_slot_lookup_key(s.start_time))
                if values is None:
                    continue

                filled = False

                if s.wind_speed_ms is None:
                    raw = values.get("windSpeed")
                    if raw is not None:
                        try:
                            # units=metric → m/s already
                            s.wind_speed_ms = float(raw)
                            filled = True
                        except (TypeError, ValueError):
                            pass

                if s.cloud_cover_pct is None:
                    raw = values.get("cloudCover")
                    if raw is not None:
                        try:
                            s.cloud_cover_pct = float(raw)
                            filled = True
                        except (TypeError, ValueError):
                            pass

                if filled and not s.weather_source:
                    s.weather_source = "tomorrow_io"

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
            log.warning("tomorrow.io hydrate aborted: %s", exc)

        return slots
