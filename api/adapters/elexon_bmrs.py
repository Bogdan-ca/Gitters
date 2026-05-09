"""Elexon BMRS Insights adapter — UK system imbalance prices.

Elexon is the GB Balancing & Settlement Code company; BMRS publishes the
post-balancing system buy/sell prices per 30-minute settlement period.
The "system price" is the spot price the GB market actually cleared at
after balancing actions — when it goes negative, the operator was paying
generators (or consumers) to absorb surplus, which is exactly the signal
the optimizer's ``negative_price`` mode wants for GB.

Endpoint:
    ``GET https://data.elexon.co.uk/bmrs/api/v1/balancing/settlement/system-prices/{settlementDate}``

Auth: none required (confirmed against the 2026 BMRS Insights API docs).

Granularity: 30-minute settlement periods (1..48 per day, period 1 starts
at 00:00 UK local). We take the on-the-hour periods (1, 3, 5, ...) so each
hour-aligned ``CandidateSlot`` gets one price.

Currency conversion: Elexon returns £/MWh. We multiply by a constant
EUR/GBP rate (``_GBP_TO_EUR``) to align with the EUR-denominated fields
on ``CandidateSlot``. The rate is hardcoded — refreshing it is a manual
operation, but day-ahead arbitrage decisions are dominated by the
direction of the price (sign), not the absolute level, so a stale FX
rate does not corrupt the optimizer's choices.

Fields populated (only on ``slot.region == "GB"``):
    * ``system_price_eur_per_mwh`` — average of system buy/sell, EUR/MWh
    * ``is_negative_price``        — True iff the converted price < 0
    * ``day_ahead_price_eur_per_mwh`` — only set if still 0.0 (we don't
      overwrite Energy-Charts values; in practice Energy-Charts has no GB
      bidding zone, so GB slots end up populated from this adapter).

Failure mode: silent skip per date. Fetch errors are logged at WARNING.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from api.adapters import cache
from api.adapters.base import regions
from api.contracts import CandidateSlot

log = logging.getLogger("greenshift.adapter.elexon_bmrs")

ELEXON_BASE = "https://data.elexon.co.uk/bmrs/api/v1/balancing/settlement/system-prices"
_TTL = 1800  # 30 minutes — Elexon refreshes after each settlement period

# Hardcoded EUR/GBP FX rate. Documented assumption: the optimizer only cares
# about the sign and rough magnitude for the negative-price mode, so a fixed
# rate is good enough. Refresh manually if the £/€ pair drifts > 5%.
_GBP_TO_EUR: float = 1.17

# Match EnergyChartsAdapter — flag prices below this as "low" so the
# curtailment_only / negative_price modes treat them consistently.
_LOW_PRICE_EUR_MWH: float = 5.0


def _hour_key(dt: datetime) -> str:
    base = dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return base.replace(minute=0, second=0, microsecond=0).isoformat()


async def _fetch(settlement_date: str) -> dict[str, float]:
    """Return ``{hour_iso_utc: eur_per_mwh}`` for one settlement date.

    Elexon settlement periods are 30 minutes long; we keep the on-the-hour
    entries (settlement periods 1, 3, 5, ... = HH:00 UK local) so the result
    aligns with hour-bucketed candidate slots.
    """
    url = f"{ELEXON_BASE}/{settlement_date}"
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.get(url, params={"format": "json"})
    r.raise_for_status()
    payload: dict[str, Any] = r.json()
    rows: list[dict[str, Any]] = payload.get("data", []) or []

    by_hour: dict[str, float] = {}
    for row in rows:
        start_str = row.get("startTime")
        if not start_str:
            continue
        try:
            dt = datetime.fromisoformat(start_str.replace("Z", "+00:00"))
        except ValueError:
            continue
        # Only keep on-the-hour samples. Settlement periods 1, 3, 5, ...
        # land on HH:00 in UK local time; converting to UTC preserves that
        # alignment because UK DST shifts by whole hours.
        if dt.minute != 0:
            continue
        sell = row.get("systemSellPrice")
        buy = row.get("systemBuyPrice")
        if sell is None and buy is None:
            continue
        if sell is None:
            avg_gbp = float(buy)
        elif buy is None:
            avg_gbp = float(sell)
        else:
            avg_gbp = (float(sell) + float(buy)) / 2.0
        eur = avg_gbp * _GBP_TO_EUR
        by_hour[_hour_key(dt)] = eur
    return by_hour


async def _get_prices(settlement_date: str) -> dict[str, float]:
    return await cache.cached_fetch(
        f"elexon:bmrs:{settlement_date}", _TTL, lambda: _fetch(settlement_date)
    )


class ElexonBMRSAdapter:
    name = "elexon_bmrs"

    def __init__(self, regions_map: dict[str, dict] | None = None) -> None:
        self.regions = regions_map or regions()

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        gb_slots = [s for s in slots if s.region == "GB"]
        if not gb_slots:
            return slots

        # Elexon system-prices is settled-only (no forecast). Cover yesterday
        # → tomorrow so any slot whose hour has already cleared is filled in;
        # future slots stay None until that hour settles. The forward-looking
        # GB price feed is paid (N2EX/APX direct or ENTSO-E with a token).
        today = datetime.now(timezone.utc).date()
        dates = [
            (today - timedelta(days=1)).isoformat(),
            today.isoformat(),
            (today + timedelta(days=1)).isoformat(),
        ]

        merged: dict[str, float] = {}
        for d in dates:
            try:
                merged.update(await _get_prices(d))
            except Exception as exc:
                log.warning("elexon BMRS fetch failed for %s: %s", d, exc)
                continue

        if not merged:
            return slots

        for s in gb_slots:
            price = merged.get(_hour_key(s.start_time))
            if price is None:
                continue
            s.system_price_eur_per_mwh = price
            if price < 0:
                s.is_negative_price = True
            if price < _LOW_PRICE_EUR_MWH:
                s.is_low_price = True
            # Only fill day_ahead_price if no other adapter has set it. In
            # practice Energy-Charts has no GB zone, so GB slots end up
            # populated from this adapter.
            if s.day_ahead_price_eur_per_mwh == 0.0:
                s.day_ahead_price_eur_per_mwh = price
        return slots
