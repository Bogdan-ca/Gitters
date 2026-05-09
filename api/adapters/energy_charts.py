"""energy-charts.info day-ahead price adapter (no auth).

Public republisher of EU wholesale market prices, run by Fraunhofer ISE.
Used as the no-credentials price source so the negative-price story works
without the 1–3 day ENTSO-E registration. When ``ENTSOE_TOKEN`` is set,
``ENTSOEPricesAdapter`` runs after this one and overrides per slot.

Endpoint: ``GET https://api.energy-charts.info/price?bzn={zone}&start=&end=``
Granularity: 15-minute intervals. We bucket to the hour by taking the price
at the top of the hour (matches the day-ahead market convention).

Bidding-zone codes per region:
    DE  -> DE-LU   (one bidding zone covers DE + LU)
    DK1 -> DK1
    ES  -> ES
    FR  -> FR
    RO  -> RO

Failure mode: silent skip per zone, leaves price fields untouched.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

import httpx

from api.adapters import cache
from api.adapters.base import regions
from api.contracts import CandidateSlot

log = logging.getLogger("greenshift.adapter.energy_charts")

ENERGY_CHARTS_BASE = "https://api.energy-charts.info/price"
_TTL = 3600
_FORECAST_HOURS = 48
_LOW_PRICE_EUR_MWH = 5.0

# Region code -> energy-charts bidding zone identifier.
_BZN: dict[str, str] = {
    "DE":  "DE-LU",
    "DK1": "DK1",
    "ES":  "ES",
    "FR":  "FR",
    "RO":  "RO",
}


def _hour_key(dt: datetime) -> str:
    base = dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return base.replace(minute=0, second=0, microsecond=0).isoformat()


async def _fetch(bzn: str) -> dict[str, float]:
    """Return ``{hour_iso_utc: eur_per_mwh}`` for the next 48h.

    The API returns 15-min granularity. We keep only the on-the-hour samples
    so each ``CandidateSlot`` (which is hour-aligned) gets a single price.
    """
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    end = now.replace(microsecond=0) + _delta_hours(_FORECAST_HOURS)
    params = {
        "bzn": bzn,
        "start": now.strftime("%Y-%m-%dT%H:%MZ"),
        "end": end.strftime("%Y-%m-%dT%H:%MZ"),
    }
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.get(ENERGY_CHARTS_BASE, params=params)
    r.raise_for_status()
    payload: dict[str, Any] = r.json()
    seconds: list[int] = payload.get("unix_seconds", []) or []
    prices: list[Any] = payload.get("price", []) or []

    by_hour: dict[str, float] = {}
    for ts, price in zip(seconds, prices):
        if price is None:
            continue
        dt = datetime.fromtimestamp(int(ts), tz=timezone.utc)
        # Day-ahead clearing prices are constant across the hour — taking
        # the on-the-hour sample matches the wholesale market convention.
        if dt.minute != 0:
            continue
        by_hour[_hour_key(dt)] = float(price)
    return by_hour


def _delta_hours(n: int):
    from datetime import timedelta
    return timedelta(hours=n)


async def _get_prices(bzn: str) -> dict[str, float]:
    return await cache.cached_fetch(
        f"energycharts:{bzn}", _TTL, lambda: _fetch(bzn)
    )


class EnergyChartsAdapter:
    name = "energy_charts"

    def __init__(self, regions_map: dict[str, dict] | None = None) -> None:
        self.regions = regions_map or regions()

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        zones_needed = {s.region for s in slots if s.region in _BZN}
        windows: dict[str, dict[str, float]] = {}
        for region in zones_needed:
            bzn = _BZN[region]
            try:
                windows[region] = await _get_prices(bzn)
            except Exception as exc:
                log.warning("energy-charts fetch failed for %s (%s): %s", region, bzn, exc)
                windows[region] = {}

        for s in slots:
            mapping = windows.get(s.region)
            if not mapping:
                continue
            price = mapping.get(_hour_key(s.start_time))
            if price is None:
                continue
            s.day_ahead_price_eur_per_mwh = price
            s.is_negative_price = price < 0
            s.is_low_price = price < _LOW_PRICE_EUR_MWH
        return slots
