"""Open-Meteo weather adapter (spec §4.6).

Cheap context for the agent's narrative ("strong wind", "clear sky during
daylight"). No auth, no key. Silent skip on failure — only the narrative
quality degrades, the optimizer is unaffected.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

import httpx

from api.adapters import cache
from api.adapters.base import regions
from api.contracts import CandidateSlot

log = logging.getLogger("greenshift.adapter.open_meteo")

OMETEO_BASE = "https://api.open-meteo.com/v1/forecast"
_TTL = 3600
_WIND_STRONG_MS = 8.0
_CLOUD_CLEAR_PCT = 30


async def _fetch(lat: float, lng: float) -> dict[str, Any]:
    params = {
        "latitude": lat,
        "longitude": lng,
        "hourly": "wind_speed_10m,cloud_cover",
        "wind_speed_unit": "ms",   # ask the API for m/s directly
        "forecast_days": 3,
        "timezone": "UTC",
    }
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.get(OMETEO_BASE, params=params)
    r.raise_for_status()
    return r.json()


async def _get_forecast(region: str, lat: float, lng: float) -> dict[str, Any]:
    return await cache.cached_fetch(
        f"openmeteo:{region}", _TTL, lambda: _fetch(lat, lng)
    )


def _narrate(wind_ms: float | None, cloud_pct: float | None, hour: int) -> str:
    bits: list[str] = []
    if wind_ms is not None and wind_ms > _WIND_STRONG_MS:
        bits.append("strong wind")
    if cloud_pct is not None and cloud_pct < _CLOUD_CLEAR_PCT and 8 <= hour <= 18:
        bits.append("clear sky during daylight")
    return ", ".join(bits)


def _slot_lookup_key(start_time: datetime) -> str:
    """Open-Meteo's hourly.time entries are 'YYYY-MM-DDTHH:00' (no seconds, no tz)."""
    dt = start_time.astimezone(timezone.utc) if start_time.tzinfo else start_time
    return dt.strftime("%Y-%m-%dT%H:00")


class OpenMeteoAdapter:
    name = "open_meteo"

    # Process-wide kill switch. Open-Meteo's free tier rate-limits to ~10k
    # calls/day; the boot-time seed (60 pairs × ~20 regions) blows through
    # the per-minute cap and every subsequent call returns 429. Once we
    # see one we stop trying for the rest of the process so the seed
    # finishes in seconds instead of minutes of useless retries.
    _disabled: bool = False

    def __init__(self, regions_map: dict[str, dict] | None = None) -> None:
        self.regions = regions_map or regions()

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        if OpenMeteoAdapter._disabled:
            return slots

        zones = {s.region for s in slots if s.region in self.regions}
        forecasts: dict[str, dict[str, Any]] = {}
        for region in zones:
            cfg = self.regions[region]
            try:
                forecasts[region] = await _get_forecast(region, cfg["lat"], cfg["lng"])
            except httpx.HTTPStatusError as exc:
                # 429 / 4xx — endpoint is rejecting us, every region will
                # do the same. Disable the adapter for the rest of the
                # process and bail.
                if 400 <= exc.response.status_code < 500:
                    log.warning(
                        "open-meteo disabled for this process: %s",
                        exc.response.status_code,
                    )
                    OpenMeteoAdapter._disabled = True
                    return slots
                log.warning("open-meteo fetch failed for %s: %s", region, exc)
                forecasts[region] = {}
            except Exception as exc:
                log.warning("open-meteo fetch failed for %s: %s", region, exc)
                forecasts[region] = {}

        for s in slots:
            payload = forecasts.get(s.region) or {}
            hourly = payload.get("hourly", {}) or {}
            times = hourly.get("time", []) or []
            try:
                idx = times.index(_slot_lookup_key(s.start_time))
            except ValueError:
                continue
            wind = hourly.get("wind_speed_10m", []) or []
            cloud = hourly.get("cloud_cover", []) or []
            wind_ms = float(wind[idx]) if idx < len(wind) and wind[idx] is not None else None
            cloud_pct = float(cloud[idx]) if idx < len(cloud) and cloud[idx] is not None else None
            filled = False
            if wind_ms is not None:
                s.wind_speed_ms = wind_ms
                filled = True
            if cloud_pct is not None:
                s.cloud_cover_pct = cloud_pct
                filled = True
            hour_utc = (s.start_time.astimezone(timezone.utc) if s.start_time.tzinfo else s.start_time).hour
            narrative = _narrate(wind_ms, cloud_pct, hour_utc)
            # Only overwrite an existing narrative when we actually have one
            # to write — otherwise we'd wipe whatever the mock baseline
            # populated for this slot.
            if narrative:
                s.weather_narrative = narrative
            if filled:
                s.weather_source = "open_meteo"
        return slots
