"""Energinet CO2Emis / CO2EmisProg adapter (Danish TSO official open data).

API:        https://api.energidataservice.dk/dataset/CO2Emis
            https://api.energidataservice.dk/dataset/CO2EmisProg
Owner:      Energinet — the Danish state-owned transmission system operator.
            Published as Open Data under CC-BY 4.0 via energidataservice.dk.
Auth:       None. Public, rate-limited but unauthenticated.
Fields populated (only when ``region == "DK1"``):
    - ``intensity_g_per_kwh``  — average CO2 emission intensity for the hour
                                  (g CO2 / kWh), bucketed from 5-minute samples.
    - ``intensity_source``     — ``"energinet"`` whenever a value was set.

Strategy: we hit BOTH endpoints — ``CO2EmisProg`` (forecast, next 48h) and
``CO2Emis`` (actual, past ~24h) — and prefer the actual reading for past hours
and the forecast reading for future hours. Samples are at 5-minute resolution;
we floor each timestamp to the UTC hour and average the samples per hour.

This adapter OVERRIDES the ElectricityMaps fallback for DK1: the EMaps free
tier is locked to a single zone, so for every other zone it returns the
conservative 350 g/kWh constant, which makes Denmark look unrealistically
dirty during windy nights. Energinet is the canonical source for DK1 carbon
intensity, so we let it win on conflict.

Failure mode: silent skip (per-call). Logs the exception, leaves carbon
fields untouched so the optimizer's fallback path stays clean.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from api.adapters import cache
from api.adapters.base import regions
from api.contracts import CandidateSlot

log = logging.getLogger("greenshift.adapter.energinet")

ENERGINET_BASE = "https://api.energidataservice.dk/dataset"
_TTL = 1800  # 30 min — Energinet refreshes the prog feed roughly hourly.
_FORECAST_HOURS = 48
_ACTUAL_HOURS = 24

# Region -> Energinet PriceArea code. Only DK1/DK2 are valid; we ship DK1.
_PRICE_AREA: dict[str, str] = {
    "DK1": "DK1",
}


def _hour_key(dt: datetime) -> str:
    base = dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return base.replace(minute=0, second=0, microsecond=0).isoformat()


def _parse_minutes5(ts: str) -> datetime | None:
    """Parse Energinet's ``Minutes5UTC`` field (naive ISO, UTC by contract)."""
    if not ts:
        return None
    try:
        # Energinet returns e.g. "2026-05-09T15:45:00" with no tz suffix.
        if ts.endswith("Z"):
            ts = ts[:-1]
        dt = datetime.fromisoformat(ts)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


async def _fetch(price_area: str, kind: str) -> dict[str, float]:
    """Return ``{hour_iso_utc: avg_g_per_kwh}`` for ``kind`` in {forecast,actual}.

    The dataset endpoint returns 5-minute granularity. We bucket samples to
    the UTC hour by averaging every sample whose timestamp floors there.
    """
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    if kind == "forecast":
        dataset = "CO2EmisProg"
        emission_keys = ("CO2EmissionProg", "CO2Emission")
        start = now
        end = now + timedelta(hours=_FORECAST_HOURS)
    elif kind == "actual":
        dataset = "CO2Emis"
        emission_keys = ("CO2Emission", "CO2EmissionProg")
        start = now - timedelta(hours=_ACTUAL_HOURS)
        end = now + timedelta(hours=1)
    else:
        raise ValueError(f"unknown kind: {kind}")

    params = {
        "filter": '{"PriceArea":["' + price_area + '"]}',
        "start": start.strftime("%Y-%m-%dT%H:%M"),
        "end": end.strftime("%Y-%m-%dT%H:%M"),
        "limit": "5000",
    }
    url = f"{ENERGINET_BASE}/{dataset}"
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.get(url, params=params)
    r.raise_for_status()
    payload: dict[str, Any] = r.json()
    records: list[dict[str, Any]] = payload.get("records", []) or []

    bucket_sum: dict[str, float] = {}
    bucket_n: dict[str, int] = {}
    for rec in records:
        if rec.get("PriceArea") != price_area:
            continue
        dt = _parse_minutes5(rec.get("Minutes5UTC", ""))
        if dt is None:
            continue
        value: Any = None
        for key in emission_keys:
            if rec.get(key) is not None:
                value = rec[key]
                break
        if value is None:
            continue
        try:
            v = float(value)
        except (TypeError, ValueError):
            continue
        hk = _hour_key(dt)
        bucket_sum[hk] = bucket_sum.get(hk, 0.0) + v
        bucket_n[hk] = bucket_n.get(hk, 0) + 1
    return {hk: bucket_sum[hk] / bucket_n[hk] for hk in bucket_sum if bucket_n[hk] > 0}


async def _get(price_area: str, kind: str) -> dict[str, float]:
    return await cache.cached_fetch(
        f"energinet:co2:{price_area}:{kind}", _TTL, lambda: _fetch(price_area, kind)
    )


class EnerginetAdapter:
    name = "energinet"

    def __init__(self, regions_map: dict[str, dict] | None = None) -> None:
        self.regions = regions_map or regions()

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        zones_needed = {s.region for s in slots if s.region in _PRICE_AREA}
        # area -> {hour_iso: g/kWh} for actual + forecast (forecast wins on
        # future hours, actual wins on past hours).
        actual: dict[str, dict[str, float]] = {}
        forecast: dict[str, dict[str, float]] = {}
        for region in zones_needed:
            area = _PRICE_AREA[region]
            try:
                actual[region] = await _get(area, "actual")
            except Exception as exc:
                log.warning("energinet actual fetch failed for %s: %s", area, exc)
                actual[region] = {}
            try:
                forecast[region] = await _get(area, "forecast")
            except Exception as exc:
                log.warning("energinet forecast fetch failed for %s: %s", area, exc)
                forecast[region] = {}

        now_hour = _hour_key(datetime.now(timezone.utc))
        fetched_at = datetime.now(timezone.utc)
        for s in slots:
            if s.region not in _PRICE_AREA:
                continue
            hk = _hour_key(s.start_time)
            actual_map = actual.get(s.region) or {}
            forecast_map = forecast.get(s.region) or {}
            value: float | None = None
            if hk < now_hour:
                value = actual_map.get(hk, forecast_map.get(hk))
            else:
                value = forecast_map.get(hk, actual_map.get(hk))
            if value is None:
                continue
            s.intensity_g_per_kwh = float(value)
            s.intensity_source = "energinet"
            s.fetched_at = fetched_at
        return slots
