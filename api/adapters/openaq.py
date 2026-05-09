"""OpenAQ v3 adapter — global air-quality observations (PM2.5, NO2).

Owner:    OpenAQ, a non-profit aggregator of public reference-grade and
          low-cost air-quality monitor data from worldwide networks.
License:  CC-BY 4.0 (attribute "OpenAQ" + the upstream data providers).
Auth:     Requires a free ``X-API-Key`` header — register at
          https://explore.openaq.org/register. Read from ``OPENAQ_API_KEY``.
          Without it the adapter silent-skips every region (slots returned
          unchanged); the rest of the pipeline keeps running.

Endpoints:
    GET https://api.openaq.org/v3/locations
        ?coordinates={lat},{lng}&radius=25000&limit=20
    GET https://api.openaq.org/v3/locations/{location_id}/latest

For each region we walk nearby stations from closest outward and pick the
first with a fresh PM2.5 reading and the first with NO2, both in ug/m3
(other units are skipped — NO2 ppb→ug/m3 needs T/p we don't have). AQI is
derived from PM2.5 only, US EPA breakpoint table with linear interpolation.

Cache TTL 3600s (1 hour).  Cache key: ``openaq:{region}``.
"""
from __future__ import annotations

import logging
import os
from typing import Any

import httpx

from api.adapters import cache
from api.adapters.base import regions
from api.contracts import CandidateSlot

log = logging.getLogger("greenshift.adapter.openaq")

OPENAQ_BASE = "https://api.openaq.org/v3"
_TTL = 3600
_RADIUS_M = 25000
_LIMIT = 20

_warned_missing_key = False  # process-wide one-shot info log

# US EPA PM2.5 → AQI breakpoints: (c_lo, c_hi, aqi_lo, aqi_hi)
_PM25_BANDS = [
    (0.0, 12.0, 0, 50),
    (12.1, 35.4, 51, 100),
    (35.5, 55.4, 101, 150),
    (55.5, 150.4, 151, 200),
    (150.5, 250.4, 201, 300),
    (250.5, 500.4, 301, 500),
]


def _aqi_from_pm25(pm25: float) -> int:
    if pm25 < 0:
        return 0
    for c_lo, c_hi, a_lo, a_hi in _PM25_BANDS:
        if pm25 <= c_hi:
            if c_hi == c_lo:
                return int(round(a_lo))
            return int(round(a_lo + (a_hi - a_lo) * (pm25 - c_lo) / (c_hi - c_lo)))
    return int(round(301 + (pm25 - 250.5)))


def _warn_missing_key_once() -> None:
    global _warned_missing_key
    if not _warned_missing_key:
        log.info("openaq: OPENAQ_API_KEY not set — silent-skip")
        _warned_missing_key = True


def _headers() -> dict[str, str] | None:
    key = os.environ.get("OPENAQ_API_KEY")
    if not key:
        _warn_missing_key_once()
        return None
    return {"X-API-Key": key, "Accept": "application/json"}


_UGM3 = {"ug/m3", "µg/m3", "μg/m3", "ugm3", "microgramspercubicmeter"}


def _records(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, dict):
        for k in ("results", "data"):
            if isinstance(payload.get(k), list):
                return [r for r in payload[k] if isinstance(r, dict)]
    if isinstance(payload, list):
        return [r for r in payload if isinstance(r, dict)]
    return []


def _param_name_unit(meas: dict[str, Any]) -> tuple[str, str | None]:
    p = meas.get("parameter")
    if isinstance(p, dict):
        name = str(p.get("name") or "").lower()
        unit = p.get("units") or p.get("unit")
    else:
        name = str(p or "").lower()
        unit = None
    unit = meas.get("units") or meas.get("unit") or unit
    return name, (str(unit) if unit else None)


async def _fetch_region_air_quality(lat: float, lng: float) -> dict[str, float | None]:
    """Return ``{"pm25": float|None, "no2": float|None}`` for one centroid."""
    headers = _headers()
    if headers is None:
        return {"pm25": None, "no2": None}

    params = {"coordinates": f"{lat},{lng}", "radius": _RADIUS_M, "limit": _LIMIT}
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.get(f"{OPENAQ_BASE}/locations", params=params, headers=headers)
        r.raise_for_status()
        stations = _records(r.json())

        pm25: float | None = None
        no2: float | None = None
        for st in stations:
            if pm25 is not None and no2 is not None:
                break
            loc_id = st.get("id") or st.get("locationId")
            if loc_id is None:
                continue
            try:
                lr = await c.get(
                    f"{OPENAQ_BASE}/locations/{loc_id}/latest", headers=headers
                )
                lr.raise_for_status()
            except Exception as exc:
                log.debug("openaq: latest fetch failed for loc %s: %s", loc_id, exc)
                continue
            for m in _records(lr.json()):
                name, unit = _param_name_unit(m)
                if name not in ("pm25", "no2"):
                    continue
                if not unit or unit.lower().replace(" ", "") not in _UGM3:
                    continue
                v = m.get("value")
                if not isinstance(v, (int, float)):
                    continue
                if name == "pm25" and pm25 is None:
                    pm25 = float(v)
                elif name == "no2" and no2 is None:
                    no2 = float(v)
        return {"pm25": pm25, "no2": no2}


async def _get_region_air_quality(
    region: str, lat: float, lng: float
) -> dict[str, float | None]:
    return await cache.cached_fetch(
        f"openaq:{region}", _TTL,
        lambda: _fetch_region_air_quality(lat, lng),
    )


class OpenAQAdapter:
    name = "openaq"

    def __init__(self, regions_map: dict[str, dict] | None = None) -> None:
        self.regions = regions_map or regions()

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        if os.environ.get("OPENAQ_API_KEY") is None:
            _warn_missing_key_once()
            return slots

        regions_needed = {s.region for s in slots if s.region in self.regions}
        per_region: dict[str, dict[str, float | None]] = {}
        for region in regions_needed:
            meta = self.regions.get(region) or {}
            lat, lng = meta.get("lat"), meta.get("lng")
            if not isinstance(lat, (int, float)) or not isinstance(lng, (int, float)):
                continue
            try:
                per_region[region] = await _get_region_air_quality(
                    region, float(lat), float(lng)
                )
            except Exception as exc:
                log.warning("openaq fetch failed for %s: %s", region, exc)
                per_region[region] = {"pm25": None, "no2": None}

        for s in slots:
            data = per_region.get(s.region)
            if not data:
                continue
            pm25, no2 = data.get("pm25"), data.get("no2")
            if pm25 is None and no2 is None:
                continue
            if pm25 is not None:
                s.air_quality_pm25_ug_m3 = float(pm25)
                s.air_quality_aqi = _aqi_from_pm25(float(pm25))
            if no2 is not None:
                s.air_quality_no2_ug_m3 = float(no2)
            s.air_quality_source = "openaq"
        return slots
