"""SMARD.de adapter — German subregion (TSO control-zone) generation data.

SMARD is the public energy-market data portal run by the Bundesnetzagentur
(German federal network agency). It exposes a no-auth two-step JSON API:

    1. Index — list the unix-ms timestamps for which series files exist:
       ``GET https://www.smard.de/app/chart_data/{filter}/DE/index_{resolution}.json``
       returns ``{"timestamps": [unix_ms, ...]}``

    2. Series — fetch the actual time-series for a chosen timestamp:
       ``GET https://www.smard.de/app/chart_data/{filter}/{region}/{filter}_{region}_{resolution}_{timestamp}.json``
       returns ``{"series": [[unix_ms, value], ...]}``

For the GreenShift use-case we want a per-TSO signal across the four German
control zones: 50Hertz (north-east), Amprion (west), TenneT-DE (centre/north),
and TransnetBW (south-west). SMARD does publish per-TSO realised generation,
but the precise filter IDs are not stable across the catalogue, so this
adapter uses filter ``4359`` ("Realised generation, total, hourly, all-DE")
as a documented fallback and broadcasts the same all-DE figure across the
four subregion labels. This keeps the contract honest: every DE slot gets
a populated ``subregion_intensity`` dict, and the value is "MW of realised
generation, all-DE" rather than a true per-zone breakdown.

Units: the populated values are MW (megawatts of realised generation), not
gCO2/kWh — they're a generation-volume proxy. Downstream consumers should
treat ``subregion_intensity`` as a relative signal (higher = more
generation in that zone) rather than as a carbon-intensity figure.

Failure mode: silent skip on any HTTP / parse error. Logs a WARNING and
leaves ``subregion_intensity`` empty for the affected slots.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

import httpx

from api.adapters import cache
from api.adapters.base import regions
from api.contracts import CandidateSlot

log = logging.getLogger("greenshift.adapter.smard")

SMARD_BASE = "https://www.smard.de/app/chart_data"
_TTL = 3600  # 1 hour — SMARD publishes hourly resolution series
_RESOLUTION = "hour"
_REGION_KEY = "DE"

# SMARD filter ID -> human label. 4359 = "Realised generation, all-DE,
# hourly". Used as the fallback per the module docstring: we broadcast the
# same all-DE value across the four TSO control-zone labels.
_FILTER_ID = 4359
_FILTER_LABEL = "realised_generation_total_de"

# The four German TSO control zones. Even when we use the all-DE fallback,
# every zone label gets the same value so downstream code can iterate over
# a stable set of keys.
_TSO_ZONES: tuple[str, ...] = ("50Hertz", "Amprion", "TenneT", "TransnetBW")


def _hour_key(dt: datetime) -> str:
    base = dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return base.replace(minute=0, second=0, microsecond=0).isoformat()


async def _fetch_index(filter_id: int, resolution: str) -> list[int]:
    url = f"{SMARD_BASE}/{filter_id}/{_REGION_KEY}/index_{resolution}.json"
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.get(url)
    r.raise_for_status()
    payload: dict[str, Any] = r.json()
    timestamps = payload.get("timestamps", []) or []
    return [int(ts) for ts in timestamps]


async def _fetch_series(filter_id: int, resolution: str, timestamp_ms: int) -> dict[str, float]:
    """Fetch one series file and return ``{hour_iso_utc: value_mw}``."""
    url = (
        f"{SMARD_BASE}/{filter_id}/{_REGION_KEY}/"
        f"{filter_id}_{_REGION_KEY}_{resolution}_{timestamp_ms}.json"
    )
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.get(url)
    r.raise_for_status()
    payload: dict[str, Any] = r.json()
    series = payload.get("series", []) or []
    by_hour: dict[str, float] = {}
    for entry in series:
        if not entry or len(entry) < 2:
            continue
        ts_ms, value = entry[0], entry[1]
        if value is None:
            continue
        try:
            dt = datetime.fromtimestamp(int(ts_ms) / 1000.0, tz=timezone.utc)
            by_hour[_hour_key(dt)] = float(value)
        except (TypeError, ValueError):
            continue
    return by_hour


async def _get_latest_series(filter_id: int, resolution: str) -> dict[str, float]:
    """Two-step fetch: pull the index, take the most recent timestamp,
    then pull that series file. Cached on the (filter, resolution, ts)
    triple so subsequent hydrate() calls within the TTL are free.
    """
    timestamps = await _fetch_index(filter_id, resolution)
    if not timestamps:
        return {}
    latest = max(timestamps)
    cache_key = f"smard:{filter_id}:{resolution}:{latest}"
    return await cache.cached_fetch(
        cache_key, _TTL, lambda: _fetch_series(filter_id, resolution, latest)
    )


class SMARDAdapter:
    name = "smard"

    def __init__(self, regions_map: dict[str, dict] | None = None) -> None:
        self.regions = regions_map or regions()

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        de_slots = [s for s in slots if s.region == "DE"]
        if not de_slots:
            return slots

        series: dict[str, float] = {}
        try:
            series = await _get_latest_series(_FILTER_ID, _RESOLUTION)
        except Exception as exc:
            log.warning(
                "smard fetch failed for filter %s (%s): %s",
                _FILTER_ID,
                _FILTER_LABEL,
                exc,
            )
            return slots

        if not series:
            return slots

        # Find the most recent hour the series provides; we'll use it as
        # the "current snapshot" for every DE slot. The optimizer treats
        # subregion_intensity as a regional signal, not a per-slot
        # forecast, so broadcasting the latest reading is correct.
        latest_key = max(series.keys())
        latest_value = float(series[latest_key])
        snapshot = {zone: latest_value for zone in _TSO_ZONES}

        for s in de_slots:
            # Prefer a value at the slot's own hour if SMARD happens to
            # cover it; else broadcast the latest snapshot across zones.
            hour_value = series.get(_hour_key(s.start_time))
            if hour_value is not None:
                s.subregion_intensity = {zone: float(hour_value) for zone in _TSO_ZONES}
            else:
                s.subregion_intensity = dict(snapshot)
        return slots
