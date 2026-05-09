"""Visual Crossing weather adapter (spec §4.6 backup).

Backup to Open-Meteo: only fills weather fields that are still None / "" so
the primary's values are never overwritten. Adds shortwave (GHI) data, which
Open-Meteo's free tier doesn't always provide. Silent skip when the API key
is unset or the request fails — the optimizer is unaffected.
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

log = logging.getLogger("greenshift.adapter.visual_crossing")

VC_BASE = "https://weather.visualcrossing.com/VisualCrossingWebServices/rest/services/timeline"
_TTL = 3600
_WIND_STRONG_MS = 8.0
_CLOUD_CLEAR_PCT = 30


async def _fetch(lat: float, lng: float, key: str) -> dict[str, Any]:
    url = f"{VC_BASE}/{lat},{lng}/next3days"
    params = {
        "key": key,
        "unitGroup": "metric",
        "include": "hours",
        "elements": "datetime,windspeed,cloudcover,solarradiation,solarenergy",
    }
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.get(url, params=params)
    r.raise_for_status()
    return r.json()


async def _get_forecast(region: str, lat: float, lng: float, key: str) -> dict[str, Any]:
    return await cache.cached_fetch(
        f"visual_crossing:{region}", _TTL, lambda: _fetch(lat, lng, key)
    )


def _narrate(wind_ms: float | None, cloud_pct: float | None, hour: int) -> str:
    bits: list[str] = []
    if wind_ms is not None and wind_ms > _WIND_STRONG_MS:
        bits.append("strong wind")
    if cloud_pct is not None and cloud_pct < _CLOUD_CLEAR_PCT and 8 <= hour <= 18:
        bits.append("clear sky during daylight")
    return ", ".join(bits)


def _slot_lookup_key(start_time: datetime) -> int:
    """Visual Crossing exposes ``datetimeEpoch`` (unix seconds) per hour. We
    floor the slot's start_time to the hour and compare with the hour-floor
    of each entry's epoch."""
    dt = start_time.astimezone(timezone.utc) if start_time.tzinfo else start_time
    floored = dt.replace(minute=0, second=0, microsecond=0, tzinfo=timezone.utc)
    return int(floored.timestamp())


def _index_hours(payload: dict[str, Any]) -> dict[int, dict[str, Any]]:
    """Flatten ``days[*].hours[*]`` into a map keyed by hour-floor epoch."""
    out: dict[int, dict[str, Any]] = {}
    for day in payload.get("days", []) or []:
        for hour in day.get("hours", []) or []:
            epoch = hour.get("datetimeEpoch")
            if epoch is None:
                continue
            try:
                ep_int = int(epoch)
            except (TypeError, ValueError):
                continue
            ep_floor = ep_int - (ep_int % 3600)
            out[ep_floor] = hour
    return out


class VisualCrossingAdapter:
    name = "visual_crossing"

    def __init__(self, regions_map: dict[str, dict] | None = None) -> None:
        self.regions = regions_map or regions()

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        key = os.getenv("VISUALCROSSING_API_KEY")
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
                    log.warning("visual-crossing fetch failed for %s: %s", region, exc)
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
                    raw = entry.get("windspeed")
                    if raw is not None:
                        try:
                            # API returns km/h with unitGroup=metric; convert to m/s.
                            s.wind_speed_ms = float(raw) / 3.6
                            filled = True
                        except (TypeError, ValueError):
                            pass

                if s.cloud_cover_pct is None:
                    raw = entry.get("cloudcover")
                    if raw is not None:
                        try:
                            s.cloud_cover_pct = float(raw)
                            filled = True
                        except (TypeError, ValueError):
                            pass

                if s.solar_ghi_w_m2 is None:
                    raw = entry.get("solarradiation")
                    if raw is not None:
                        try:
                            s.solar_ghi_w_m2 = float(raw)
                            filled = True
                        except (TypeError, ValueError):
                            pass

                if filled and not s.weather_source:
                    s.weather_source = "visual_crossing"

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
            log.warning("visual-crossing hydrate aborted: %s", exc)

        return slots
