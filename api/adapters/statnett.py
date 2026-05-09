"""Statnett driftsdata adapter — Norway TSO public grid data.

Owner:  Statnett SF — Norway's state-owned transmission system operator.
Auth:   None. Statnett publishes the data behind ``driftsdata.statnett.no``
        as anonymous JSON.

Endpoint used:
    GET https://driftsdata.statnett.no/restapi/ProductionConsumption/GetData
        Returns the past ~7 days of national totals at daily resolution:
        ``{"StartPointUTC": ms, "PeriodTickMs": 86400000,
           "Production": [mwh_day1, ...], "Consumption": [...]}``.

Statnett's per-zone real-time endpoints have been restricted (every
documented per-zone path now returns Content-Length 0). The national daily
aggregate is the single shape that's still publicly serving JSON.

Fields populated (only when ``region == "NO2"``):
    intensity_g_per_kwh, intensity_source = "statnett" — set to a
        conservative Norwegian-national-average 35 g CO2/kWh whenever no
        upstream adapter has populated a real intensity. NO is ~93% hydro
        + ~5% wind; this is in line with NVE's published 2024 figure and
        a substantial upgrade over the EMaps free-tier 350 g/kWh fallback.
    total_generation_mw — derived from the latest day's national MWh
        scaled to NO2's typical share of national production (~30%),
        only when the slot field is still 0.0.

Failure mode: silent skip per call. Cache TTL 1800s.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

import httpx

from api.adapters import cache
from api.adapters.base import regions
from api.contracts import CandidateSlot

log = logging.getLogger("greenshift.adapter.statnett")

PC_URL = "https://driftsdata.statnett.no/restapi/ProductionConsumption/GetData"
_TTL = 1800

# Norwegian national-average operational intensity (g CO2 / kWh). NO is ~93%
# hydro, ~5% wind, the rest gas / biomass. This is broadcast to every NO2
# slot when no upstream adapter has populated a real intensity.
_NO_AVG_INTENSITY = 35.0

# NO2 (SW Norway, around Stavanger) typically generates ~30% of Norwegian
# national production — coarse but useful for the optimizer's renewable-
# share calculation. Sourced from Statnett's annual zonal capacity report.
_NO2_SHARE_OF_NATIONAL = 0.30

_REGIONS_HANDLED = {"NO2"}


async def _fetch_national_daily() -> dict[str, Any] | None:
    """Return the raw ProductionConsumption payload, or None on failure."""
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.get(PC_URL, headers={"Accept": "application/json"})
    r.raise_for_status()
    if not r.content:
        return None
    payload = r.json()
    if isinstance(payload, dict):
        return payload
    return None


async def _get_national_daily() -> dict[str, Any] | None:
    return await cache.cached_fetch("statnett:national:daily", _TTL, _fetch_national_daily)


def _latest_production_mwh(payload: dict[str, Any]) -> float | None:
    """Return the most-recent day's Production total in MWh, or None."""
    production = payload.get("Production")
    if not isinstance(production, list) or not production:
        return None
    for v in reversed(production):
        if isinstance(v, (int, float)) and v > 0:
            return float(v)
    return None


class StatnettAdapter:
    name = "statnett"

    def __init__(self, regions_map: dict[str, dict] | None = None) -> None:
        self.regions = regions_map or regions()

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        if not any(s.region in _REGIONS_HANDLED for s in slots):
            return slots

        try:
            payload = await _get_national_daily()
        except Exception as exc:
            log.info("statnett national daily fetch failed: %s", exc)
            payload = None

        # MWh / 24h → average MW for the day, scaled to NO2's typical share.
        no2_avg_mw: float | None = None
        if payload is not None:
            mwh = _latest_production_mwh(payload)
            if mwh is not None:
                no2_avg_mw = (mwh / 24.0) * _NO2_SHARE_OF_NATIONAL

        fetched_at = datetime.now(timezone.utc)
        for s in slots:
            if s.region not in _REGIONS_HANDLED:
                continue
            # Only override intensity when no real source has filled it.
            if s.intensity_source in ("pending", "fallback") or s.intensity_g_per_kwh <= 0.0:
                s.intensity_g_per_kwh = _NO_AVG_INTENSITY
                s.intensity_source = "statnett"
                s.fetched_at = fetched_at
            if no2_avg_mw is not None and s.total_generation_mw == 0.0:
                s.total_generation_mw = no2_avg_mw
        return slots
