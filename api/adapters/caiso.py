"""CAISO Today's Outlook adapter — California ISO public fuel-mix.

Owner:  California Independent System Operator (CAISO).
Auth:   None. The "Today's Outlook" CSV is a public asset published by
        CAISO at 5-minute granularity for the current operating day.

Endpoint:
    GET https://www.caiso.com/outlook/SP/fuelsource.csv
        Columns:
            Time,Solar,Wind,Geothermal,Biomass,Biogas,Small hydro,
            Coal,Nuclear,Natural Gas,Large Hydro,Batteries,Imports,Other

Fields populated (only when ``region == "US-CAL"``):
    intensity_g_per_kwh, intensity_source = "caiso"
    wind_mw, solar_mw, nuclear_mw, fossil_mw, total_generation_mw, fossil_pct

CAISO publishes timestamps in Pacific time (PT) without a zone offset. We
treat the column as Pacific local-time, parse, then convert to UTC. CAISO
DST flips happen on the same days as the rest of the US — Python's
``zoneinfo`` handles that cleanly.

Carbon intensity is computed identically to the EIA adapter (fuel-mix ×
EPA eGRID emission factors) so the optimizer's sort is consistent across
US zones whether the EIA key is set or not.

This adapter runs AFTER the EIA adapter so that whenever an EIA key is
configured, EIA's intensity wins (it's BA-wide and slightly more current);
when EIA is unavailable, CAISO is the no-auth backstop for California.

Cache TTL 600s. Failure mode: silent skip.
"""
from __future__ import annotations

import csv
import io
import logging
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from api.adapters import cache
from api.adapters.base import regions
from api.contracts import CandidateSlot

log = logging.getLogger("greenshift.adapter.caiso")

CAISO_URL = "https://www.caiso.com/outlook/current/fuelsource.csv"
_TTL = 600  # CAISO refreshes every 5 minutes, but we don't need that fresh.
_PT = ZoneInfo("America/Los_Angeles")

# Column → fuel-mix bucket. Anything not listed here is bundled into
# ``other`` (treated as biomass-equivalent, EF 600).
_BUCKETS: dict[str, str] = {
    "Solar": "solar",
    "Wind": "wind",
    "Geothermal": "other",
    "Biomass": "other",
    "Biogas": "other",
    "Small hydro": "hydro",
    "Coal": "fossil",
    "Nuclear": "nuclear",
    "Natural Gas": "fossil",
    "Large Hydro": "hydro",
    "Batteries": "other",  # net battery output; can be negative.
    "Imports": "other",    # imported power, unknown mix → conservative.
    "Other": "other",
}

# g CO2 / kWh per bucket (matches eia.py for cross-region consistency).
_BUCKET_EF: dict[str, float] = {
    "fossil":  500.0,  # blended NG-dominant in California (gas ~440, very little coal).
    "nuclear":   0.0,
    "wind":      0.0,
    "solar":     0.0,
    "hydro":     0.0,
    "other":   400.0,  # imports + biomass + geothermal blend.
}


def _hour_key(dt: datetime) -> str:
    base = dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return base.replace(minute=0, second=0, microsecond=0).isoformat()


def _parse_pt(time_str: str, today_utc: datetime) -> datetime | None:
    """CAISO's ``Time`` is HH:MM in Pacific time, with no date.

    We reconstruct the date by anchoring to the current Pacific-local day,
    then convert to UTC. Times after midnight that cross the UTC-day
    boundary are handled by snapping to whichever date is closer to "now".
    """
    if not time_str:
        return None
    try:
        hh, mm = time_str.split(":")
        hour, minute = int(hh), int(mm)
    except ValueError:
        return None
    today_pt = today_utc.astimezone(_PT)
    candidate = today_pt.replace(hour=hour, minute=minute, second=0, microsecond=0)
    # Snap to the closer of today / yesterday in case the CSV starts past
    # midnight UTC but before midnight PT.
    candidates = [
        candidate,
        candidate - timedelta(days=1),
        candidate + timedelta(days=1),
    ]
    best = min(candidates, key=lambda c: abs((c - today_pt).total_seconds()))
    return best.astimezone(timezone.utc)


async def _fetch_csv() -> list[dict[str, Any]]:
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.get(CAISO_URL, headers={"Accept": "text/csv"})
    r.raise_for_status()
    text = r.text
    reader = csv.DictReader(io.StringIO(text))
    return [dict(row) for row in reader]


async def _get_csv() -> list[dict[str, Any]]:
    return await cache.cached_fetch("caiso:outlook:fuelsource", _TTL, _fetch_csv)


def _bucket_row(row: dict[str, Any]) -> dict[str, float]:
    """Aggregate a CAISO row into bucket → MW totals."""
    out: dict[str, float] = {"fossil": 0.0, "nuclear": 0.0, "wind": 0.0,
                             "solar": 0.0, "hydro": 0.0, "other": 0.0}
    for col, bucket in _BUCKETS.items():
        raw = row.get(col)
        if raw is None or raw == "":
            continue
        try:
            mw = float(raw)
        except (TypeError, ValueError):
            continue
        # Imports / batteries can be negative (export). For the renewable
        # share computation we want absolute MW flowing through the grid.
        out[bucket] += abs(mw)
    return out


def _hourly_average(rows: list[dict[str, Any]]) -> dict[str, dict[str, float]]:
    """Bucket 5-minute rows into UTC hours, averaging within each hour."""
    now_utc = datetime.now(timezone.utc)
    hour_buckets: dict[str, list[dict[str, float]]] = {}
    for row in rows:
        ts = _parse_pt(row.get("Time", ""), now_utc)
        if ts is None:
            continue
        hk = _hour_key(ts)
        hour_buckets.setdefault(hk, []).append(_bucket_row(row))

    averaged: dict[str, dict[str, float]] = {}
    for hk, samples in hour_buckets.items():
        if not samples:
            continue
        n = len(samples)
        agg = {b: 0.0 for b in samples[0]}
        for s in samples:
            for b, v in s.items():
                agg[b] += v
        averaged[hk] = {b: v / n for b, v in agg.items()}
    return averaged


def _intensity_from_buckets(buckets: dict[str, float]) -> tuple[float, float, float]:
    total = sum(buckets.values())
    if total <= 0:
        return 0.0, 0.0, 0.0
    weighted = 0.0
    for bucket, mw in buckets.items():
        weighted += (mw / total) * _BUCKET_EF.get(bucket, 0.0)
    fossil_pct = 100.0 * buckets.get("fossil", 0.0) / total
    return weighted, total, fossil_pct


class CAISOAdapter:
    name = "caiso"

    def __init__(self, regions_map: dict[str, dict] | None = None) -> None:
        self.regions = regions_map or regions()

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        if not any(s.region == "US-CAL" for s in slots):
            return slots

        try:
            rows = await _get_csv()
        except Exception as exc:
            log.warning("caiso fetch failed: %s", exc)
            return slots
        if not rows:
            return slots

        averaged = _hourly_average(rows)
        if not averaged:
            return slots
        # Broadcast the latest observed hour to future slots — the CSV only
        # covers the operating day, so future hours have no native value.
        latest_hk = max(averaged.keys())
        latest = averaged[latest_hk]

        fetched_at = datetime.now(timezone.utc)
        for s in slots:
            if s.region != "US-CAL":
                continue
            buckets = averaged.get(_hour_key(s.start_time), latest)
            if not buckets:
                continue
            g, total, fossil_pct = _intensity_from_buckets(buckets)
            if total <= 0:
                continue
            # Only fill when EIA hasn't already populated this slot — EIA's
            # data is BA-wide and is the preferred path when available.
            if s.intensity_source not in ("eia",):
                s.intensity_g_per_kwh = g
                s.intensity_source = "caiso"
                s.fossil_pct = fossil_pct
                s.fetched_at = fetched_at
            if s.total_generation_mw == 0.0:
                s.total_generation_mw = total
            if s.wind_mw == 0.0:
                s.wind_mw = buckets.get("wind", 0.0)
            if s.solar_mw == 0.0:
                s.solar_mw = buckets.get("solar", 0.0)
            if s.nuclear_mw == 0.0:
                s.nuclear_mw = buckets.get("nuclear", 0.0)
            if s.fossil_mw == 0.0:
                s.fossil_mw = buckets.get("fossil", 0.0)
        return slots
