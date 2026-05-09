"""EIA v2 adapter — US Balancing Authority hourly grid data.

Owner:  U.S. Energy Information Administration (EIA), Department of Energy.
Auth:   ``EIA_API_KEY`` (free, instant signup at eia.gov/opendata/register).
        Without a key the adapter silent-skips US slots; the rest of the
        pipeline (ElectricityMaps fallback, weather, GPU pricing) still runs.

Endpoints used:

    GET /v2/electricity/rto/fuel-type-data/data/
        ?facets[respondent][]=<BA>&data[0]=value&frequency=hourly
        — hourly generation by fuel type per Balancing Authority.
        Fuel type codes returned: COL, NG, NUC, OIL, OTH, SUN, WAT, WND.

    GET /v2/electricity/rto/region-data/data/
        ?facets[respondent][]=<BA>&facets[type][]=D&data[0]=value
        — hourly demand (MW) per BA. Used as a sanity-check signal.

Carbon intensity is computed as a fuel-mix × emission-factor weighting:

      intensity_g_per_kwh = Σ_fuel (gen_mw_fuel / total_gen_mw) × ef_fuel

The factors below are operational direct-combustion emission rates from EIA
form 923 / EPA eGRID national averages — coal ~960, gas ~440, oil ~720,
hydro/wind/solar/nuclear 0, "other" treated as 600 (mostly biomass+waste).
This is the same approach WattTime uses for marginal-on-grid scoring. It's
not lifecycle and it's not WattTime-quality marginal data, but it's
directionally correct and free.

Fields populated (only when ``region`` has an ``eia_respondent`` in
``regions.json``):

    intensity_g_per_kwh, intensity_source = "eia"
    wind_mw, solar_mw, nuclear_mw, fossil_mw, total_generation_mw
    fossil_pct (derived from the same mix)

The EIA hourly feed lags by 1-3 hours and only covers historical data —
future slots fall back to the most recent hour's intensity broadcast forward
(same approach as the EMaps free-tier path; better-than-fallback for the
optimizer's sort).

Cache TTL 1800s (EIA refreshes hourly).
Cache key:  ``eia:fuel-type:{BA}``  /  ``eia:demand:{BA}``.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from api.adapters import cache
from api.adapters.base import regions
from api.contracts import CandidateSlot

log = logging.getLogger("greenshift.adapter.eia")

EIA_BASE = "https://api.eia.gov/v2/electricity/rto"
_TTL = 1800
_LOOKBACK_HOURS = 24
_FORECAST_BROADCAST_HOURS = 48

# EIA fuel-type code → bucket on the slot. ``COL`` = coal, ``NG`` = natural
# gas, ``NUC`` = nuclear, ``OIL`` = petroleum, ``OTH`` = other (biomass /
# geothermal / etc), ``SUN`` = solar, ``WAT`` = hydro, ``WND`` = wind.
_FUEL_BUCKET = {
    "COL": "fossil",
    "NG":  "fossil",
    "OIL": "fossil",
    "NUC": "nuclear",
    "WND": "wind",
    "SUN": "solar",
    "WAT": "hydro",
    "OTH": "other",
}

# Operational g CO2 / kWh by fuel — eGRID national averages, rounded.
# Hydro / wind / solar / nuclear are zero at the busbar; lifecycle would be
# nonzero but the entire pipeline uses operational, so we stay consistent.
_FUEL_EF: dict[str, float] = {
    "COL": 960.0,
    "NG":  440.0,
    "OIL": 720.0,
    "NUC":   0.0,
    "WAT":   0.0,
    "WND":   0.0,
    "SUN":   0.0,
    "OTH": 600.0,  # biomass dominates the "other" bucket on most US BAs.
}


def _api_key() -> str | None:
    return os.getenv("EIA_API_KEY")


def _hour_key(dt: datetime) -> str:
    base = dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return base.replace(minute=0, second=0, microsecond=0).isoformat()


def _parse_period(period: str) -> datetime | None:
    """EIA's ``period`` is ISO-ish — usually ``YYYY-MM-DDTHH`` (no offset, UTC)."""
    if not period:
        return None
    try:
        # Handle both ``2026-05-09T15`` and ``2026-05-09T15:00:00`` forms.
        if len(period) == 13:
            dt = datetime.strptime(period, "%Y-%m-%dT%H")
        else:
            dt = datetime.fromisoformat(period.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


async def _fetch_fuel_mix(respondent: str) -> dict[str, dict[str, float]]:
    """Return ``{hour_iso_utc: {fuel_code: mw}}`` for the past ``_LOOKBACK_HOURS``."""
    key = _api_key()
    if not key:
        return {}
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    start = now - timedelta(hours=_LOOKBACK_HOURS)
    params = {
        "api_key": key,
        "frequency": "hourly",
        "data[0]": "value",
        "facets[respondent][]": respondent,
        "start": start.strftime("%Y-%m-%dT%H"),
        "sort[0][column]": "period",
        "sort[0][direction]": "desc",
        "offset": "0",
        # 8 fuel types × 24 hours = 192 max; pad for safety.
        "length": "5000",
    }
    url = f"{EIA_BASE}/fuel-type-data/data/"
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.get(url, params=params)
    r.raise_for_status()
    payload = r.json()
    rows = (payload.get("response") or {}).get("data") or []

    by_hour: dict[str, dict[str, float]] = {}
    for rec in rows:
        dt = _parse_period(rec.get("period", ""))
        if dt is None:
            continue
        fuel = rec.get("fueltype")
        if fuel not in _FUEL_BUCKET:
            continue
        try:
            mw = float(rec.get("value") or 0)
        except (TypeError, ValueError):
            continue
        hk = _hour_key(dt)
        bucket = by_hour.setdefault(hk, {})
        # EIA can repeat (BA, fuel, period) rows during republishing — keep
        # the largest absolute value (latest revision tends to be largest).
        prev = bucket.get(fuel)
        if prev is None or abs(mw) > abs(prev):
            bucket[fuel] = mw
    return by_hour


async def _fetch_demand(respondent: str) -> dict[str, float]:
    """Return ``{hour_iso_utc: demand_mw}`` for the past ``_LOOKBACK_HOURS``."""
    key = _api_key()
    if not key:
        return {}
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    start = now - timedelta(hours=_LOOKBACK_HOURS)
    params = {
        "api_key": key,
        "frequency": "hourly",
        "data[0]": "value",
        "facets[respondent][]": respondent,
        "facets[type][]": "D",  # D = demand (vs NG = net generation, TI = interchange)
        "start": start.strftime("%Y-%m-%dT%H"),
        "sort[0][column]": "period",
        "sort[0][direction]": "desc",
        "offset": "0",
        "length": "500",
    }
    url = f"{EIA_BASE}/region-data/data/"
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.get(url, params=params)
    r.raise_for_status()
    payload = r.json()
    rows = (payload.get("response") or {}).get("data") or []

    by_hour: dict[str, float] = {}
    for rec in rows:
        dt = _parse_period(rec.get("period", ""))
        if dt is None:
            continue
        try:
            mw = float(rec.get("value") or 0)
        except (TypeError, ValueError):
            continue
        by_hour[_hour_key(dt)] = mw
    return by_hour


async def _get_fuel_mix(respondent: str) -> dict[str, dict[str, float]]:
    return await cache.cached_fetch(
        f"eia:fuel-type:{respondent}", _TTL, lambda: _fetch_fuel_mix(respondent)
    )


async def _get_demand(respondent: str) -> dict[str, float]:
    return await cache.cached_fetch(
        f"eia:demand:{respondent}", _TTL, lambda: _fetch_demand(respondent)
    )


def _intensity_from_mix(mix: dict[str, float]) -> tuple[float, float, float]:
    """Return (g_per_kwh, total_mw, fossil_pct) from a single hour's fuel-mix dict."""
    total = sum(abs(v) for v in mix.values())
    if total <= 0:
        return 0.0, 0.0, 0.0
    weighted_g = 0.0
    fossil_mw = 0.0
    for fuel, mw in mix.items():
        ef = _FUEL_EF.get(fuel, 0.0)
        share = abs(mw) / total
        weighted_g += share * ef
        if _FUEL_BUCKET.get(fuel) == "fossil":
            fossil_mw += abs(mw)
    fossil_pct = 100.0 * fossil_mw / total
    return weighted_g, total, fossil_pct


def _bucket_mw(mix: dict[str, float]) -> tuple[float, float, float, float]:
    """Return (wind_mw, solar_mw, nuclear_mw, fossil_mw) from a fuel-mix dict."""
    wind = solar = nuclear = fossil = 0.0
    for fuel, mw in mix.items():
        bucket = _FUEL_BUCKET.get(fuel)
        v = abs(mw)
        if bucket == "wind":
            wind += v
        elif bucket == "solar":
            solar += v
        elif bucket == "nuclear":
            nuclear += v
        elif bucket == "fossil":
            fossil += v
    return wind, solar, nuclear, fossil


def _latest_mix(mixes: dict[str, dict[str, float]]) -> tuple[str, dict[str, float]] | None:
    """Pick the most-recent (hour_iso, fuel_mix) entry."""
    if not mixes:
        return None
    latest_hk = max(mixes.keys())
    return latest_hk, mixes[latest_hk]


class EIAAdapter:
    name = "eia"

    def __init__(self, regions_map: dict[str, dict] | None = None) -> None:
        self.regions = regions_map or regions()

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        if not _api_key():
            return slots

        # Build the set of (region, respondent) pairs we actually need.
        wanted: dict[str, str] = {}
        for s in slots:
            meta = self.regions.get(s.region) or {}
            ba = meta.get("eia_respondent")
            if ba:
                wanted[s.region] = ba
        if not wanted:
            return slots

        mix_by_region: dict[str, dict[str, dict[str, float]]] = {}
        for region, ba in wanted.items():
            try:
                mix_by_region[region] = await _get_fuel_mix(ba)
            except Exception as exc:
                log.warning("eia fuel-type fetch failed for %s (%s): %s", region, ba, exc)
                mix_by_region[region] = {}

        fetched_at = datetime.now(timezone.utc)
        # The fuel-mix feed lags by ~2h. For future-hour slots and any gap
        # in the past window we broadcast the most-recent observed mix —
        # better-than-zero signal for the optimizer's sort.
        latest_by_region: dict[str, tuple[str, dict[str, float]] | None] = {
            r: _latest_mix(m) for r, m in mix_by_region.items()
        }

        for s in slots:
            if s.region not in wanted:
                continue
            mix_map = mix_by_region.get(s.region) or {}
            latest = latest_by_region.get(s.region)
            hk = _hour_key(s.start_time)

            mix = mix_map.get(hk)
            if mix is None and latest is not None:
                # Broadcast the latest observed mix forward (and into the
                # most-recent past gaps). Limit how far we broadcast so very
                # stale data isn't disguised as fresh.
                latest_hk, latest_mix = latest
                try:
                    age = abs(
                        datetime.fromisoformat(hk) - datetime.fromisoformat(latest_hk)
                    )
                except ValueError:
                    age = timedelta(hours=_FORECAST_BROADCAST_HOURS + 1)
                if age <= timedelta(hours=_FORECAST_BROADCAST_HOURS):
                    mix = latest_mix
            if not mix:
                continue

            g_per_kwh, total, fossil_pct = _intensity_from_mix(mix)
            if total <= 0:
                continue
            s.intensity_g_per_kwh = g_per_kwh
            s.intensity_source = "eia"
            s.fossil_pct = fossil_pct
            s.total_generation_mw = total
            wind, solar, nuclear, fossil = _bucket_mw(mix)
            # Don't clobber a non-zero value from another source (defensive
            # — no other US adapter writes today, but keeps the pipeline
            # consistent with the EU adapter rules).
            if s.wind_mw == 0.0:
                s.wind_mw = wind
            if s.solar_mw == 0.0:
                s.solar_mw = solar
            if s.nuclear_mw == 0.0:
                s.nuclear_mw = nuclear
            if s.fossil_mw == 0.0:
                s.fossil_mw = fossil
            s.fetched_at = fetched_at
        return slots
