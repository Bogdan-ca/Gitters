"""ENTSO-E day-ahead price adapter (spec §4.2).

Negative wholesale prices are the headline signal: when the market clears
below zero, generators are paying consumers to take the energy. Scheduling
flexible compute into those hours lets the optimizer claim near-zero
marginal carbon honestly — no curtailment heuristic required.

Falls back silently to ``is_negative_price=False`` if ENTSO-E is unreachable
or the token is unset (the optimizer treats that as the conservative case).
"""
from __future__ import annotations

import logging
import os
from typing import Any

import pandas as pd

from api.adapters import cache
from api.adapters.base import regions
from api.contracts import CandidateSlot

log = logging.getLogger("greenshift.adapter.entsoe_prices")

_TTL = 3600  # 1 hour
_FORECAST_HOURS = 48
_LOW_PRICE_EUR_MWH = 5.0


def _token() -> str | None:
    return os.getenv("ENTSOE_TOKEN")


def _client():
    """Lazy import so the module can be loaded without entsoe-py at import time."""
    from entsoe import EntsoePandasClient

    token = _token()
    if not token:
        raise RuntimeError("ENTSOE_TOKEN not set")
    return EntsoePandasClient(api_key=token)


def _series_to_records(series: pd.Series) -> list[dict[str, Any]]:
    return [
        {"datetime": ts.isoformat(), "price": float(val)}
        for ts, val in series.items()
        if pd.notna(val)
    ]


def _records_to_series(records: list[dict[str, Any]]) -> pd.Series:
    if not records:
        return pd.Series(dtype="float64")
    idx = pd.to_datetime([r["datetime"] for r in records], utc=True)
    return pd.Series([r["price"] for r in records], index=idx, dtype="float64")


async def _fetch_prices(eic: str) -> list[dict[str, Any]]:
    client = _client()
    now = pd.Timestamp.utcnow().floor("h")
    series = client.query_day_ahead_prices(
        eic, start=now, end=now + pd.Timedelta(hours=_FORECAST_HOURS)
    )
    if series is None:
        return []
    if not isinstance(series.index, pd.DatetimeIndex):
        return []
    if series.index.tz is None:
        series.index = series.index.tz_localize("UTC")
    else:
        series.index = series.index.tz_convert("UTC")
    return _series_to_records(series)


async def _get_prices(eic: str) -> pd.Series:
    records = await cache.cached_fetch(
        f"entsoe:prices:{eic}", _TTL, lambda: _fetch_prices(eic)
    )
    return _records_to_series(records)


class ENTSOEPricesAdapter:
    name = "entsoe_prices"

    def __init__(self, regions_map: dict[str, dict] | None = None) -> None:
        self.regions = regions_map or regions()

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        zones_needed = {s.region for s in slots if s.region in self.regions}
        windows: dict[str, pd.Series] = {}
        for region in zones_needed:
            eic = self.regions[region]["entsoe_eic"]
            try:
                windows[region] = await _get_prices(eic)
            except Exception as exc:
                log.warning("entsoe prices fetch failed for %s (%s): %s", region, eic, exc)
                windows[region] = pd.Series(dtype="float64")

        for s in slots:
            series = windows.get(s.region)
            if series is None or series.empty:
                continue
            ts = pd.Timestamp(s.start_time)
            ts = ts.tz_convert("UTC") if ts.tzinfo else ts.tz_localize("UTC")
            try:
                price = series.asof(ts)
            except (KeyError, ValueError):
                continue
            if pd.isna(price):
                continue
            price = float(price)
            s.day_ahead_price_eur_per_mwh = price
            s.is_negative_price = price < 0
            s.is_low_price = price < _LOW_PRICE_EUR_MWH
        return slots
