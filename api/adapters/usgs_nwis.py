"""USGS NWIS (National Water Information System) streamflow adapter.

Owner: U.S. Geological Survey. NWIS publishes real-time and historical
hydrologic data from tens of thousands of stream gauges across the United
States. All data are U.S. Government works in the public domain — no API
key, no auth, attribution requested.

Endpoints:
    Instantaneous Values (current discharge):
        GET https://waterservices.usgs.gov/nwis/iv/
            ?format=json
            &bBox={lng-0.5},{lat-0.5},{lng+0.5},{lat+0.5}
            &parameterCd=00060        (discharge, cubic feet per second)
            &siteStatus=active

    Daily Values (30-day baseline, used as a coarse climatology proxy):
        GET https://waterservices.usgs.gov/nwis/dv/
            ?format=json &bBox=... &parameterCd=00060
            &period=P30D &siteStatus=active &statCd=00003

Method (US regions only — non-US silent-skipped):
    1. Pull every active discharge gauge inside a 1-degree (~110 km) bbox
       around the region centroid via IV; take the most recent non-null
       cfs reading per gauge; the median across gauges is the current
       regional discharge.
    2. Pull the same gauges' last-30-day mean-daily series via DV; compute
       per-gauge medians, then median across gauges = 30-day baseline.
    3. ``streamflow_anomaly_pct = 100 * current_median / baseline_median``.
       80 = 20 % below normal, 120 = 20 % above. The 30-day window is a
       documented approximation of the heavier statReportType=daily
       long-record climatology (which is too slow for this adapter).

Failure modes: silent-skip on any HTTP / parse error per region. If the
current reading is found but the 30-day baseline is not, leave
``streamflow_anomaly_pct = None`` (better None than wrong) and emit a
debug log. Cache TTL 3600 s, key ``usgs_nwis:{region}``. Logger
``greenshift.adapter.usgs_nwis``.
"""
from __future__ import annotations

import logging
import statistics
from typing import Any

from api.contracts import CandidateSlot

log = logging.getLogger("greenshift.adapter.usgs_nwis")

NWIS_IV_BASE = "https://waterservices.usgs.gov/nwis/iv/"
NWIS_DV_BASE = "https://waterservices.usgs.gov/nwis/dv/"
_TTL = 3600
_BBOX_HALF = 0.5  # degrees, ~55 km half-width

# US BAs only — absence from this map = silent skip.
_US_REGION_COORDS: dict[str, tuple[float, float]] = {
    "US-CAL":  (36.78, -119.42),
    "US-TEX":  (31.97,  -99.90),
    "US-NY":   (40.71,  -74.00),
    "US-MIDA": (39.95,  -75.16),
    "US-NW":   (45.52, -122.68),
}


def _bbox(lat: float, lng: float) -> str:
    """USGS expects ``west,south,east,north`` (lon/lat order)."""
    return (
        f"{lng - _BBOX_HALF:.4f},{lat - _BBOX_HALF:.4f},"
        f"{lng + _BBOX_HALF:.4f},{lat + _BBOX_HALF:.4f}"
    )


async def _http_get_json(url: str, params: dict[str, Any]) -> dict[str, Any]:
    import httpx
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.get(url, params=params)
    r.raise_for_status()
    return r.json()


def _iter_time_series(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Walk WaterML-in-JSON down to the timeSeries list."""
    if not isinstance(payload, dict):
        return []
    value = payload.get("value")
    if not isinstance(value, dict):
        return []
    ts = value.get("timeSeries")
    return ts if isinstance(ts, list) else []


def _samples(ts_entry: dict[str, Any]) -> list[float]:
    """All non-null, non-negative cfs samples (USGS uses negative sentinels)."""
    out: list[float] = []
    blocks = ts_entry.get("values") if isinstance(ts_entry, dict) else None
    if not isinstance(blocks, list):
        return out
    for block in blocks:
        rows = (block or {}).get("value")
        if not isinstance(rows, list):
            continue
        for row in rows:
            raw = (row or {}).get("value")
            if raw is None or raw == "":
                continue
            try:
                f = float(raw)
            except (TypeError, ValueError):
                continue
            if f < 0:
                continue
            out.append(f)
    return out


def _latest(ts_entry: dict[str, Any]) -> float | None:
    """Most recent valid cfs sample (USGS orders ascending by dateTime)."""
    s = _samples(ts_entry)
    return s[-1] if s else None


async def _fetch_anomaly_pct(region: str, lat: float, lng: float) -> float | None:
    bbox = _bbox(lat, lng)
    iv = await _http_get_json(NWIS_IV_BASE, {
        "format": "json", "bBox": bbox,
        "parameterCd": "00060", "siteStatus": "active",
    })
    current_per_gauge = [v for v in (_latest(ts) for ts in _iter_time_series(iv)) if v is not None]
    if not current_per_gauge:
        log.debug("usgs_nwis %s: no current discharge readings in bbox", region)
        return None
    current_median = float(statistics.median(current_per_gauge))

    try:
        dv = await _http_get_json(NWIS_DV_BASE, {
            "format": "json", "bBox": bbox,
            "parameterCd": "00060", "period": "P30D",
            "siteStatus": "active", "statCd": "00003",
        })
    except Exception as exc:
        log.debug("usgs_nwis %s: current=%.1f cfs but 30-day fetch failed (%s)",
                  region, current_median, exc)
        return None

    gauge_medians: list[float] = []
    for ts in _iter_time_series(dv):
        s = _samples(ts)
        if s:
            gauge_medians.append(float(statistics.median(s)))
    if not gauge_medians:
        log.debug("usgs_nwis %s: current=%.1f cfs but no 30-day samples",
                  region, current_median)
        return None

    baseline = float(statistics.median(gauge_medians))
    if baseline <= 0:
        return None
    return 100.0 * current_median / baseline


async def _get_anomaly_pct(region: str, lat: float, lng: float) -> float | None:
    from api.adapters import cache
    return await cache.cached_fetch(
        f"usgs_nwis:{region}", _TTL,
        lambda: _fetch_anomaly_pct(region, lat, lng),
    )


class USGSNWISAdapter:
    name = "usgs_nwis"

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        regions_needed = {
            s.region for s in slots
            if s.region.startswith("US-") and s.region in _US_REGION_COORDS
        }
        if not regions_needed:
            return slots

        anomaly_by_region: dict[str, float | None] = {}
        for region in regions_needed:
            lat, lng = _US_REGION_COORDS[region]
            try:
                anomaly_by_region[region] = await _get_anomaly_pct(region, lat, lng)
            except Exception as exc:
                log.warning("usgs_nwis fetch failed for %s: %s", region, exc)
                anomaly_by_region[region] = None

        for s in slots:
            if not s.region.startswith("US-"):
                continue
            pct = anomaly_by_region.get(s.region)
            if pct is None:
                continue
            s.streamflow_anomaly_pct = pct
        return slots
