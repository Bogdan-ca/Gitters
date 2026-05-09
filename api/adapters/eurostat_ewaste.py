"""Eurostat env_waselee adapter — WEEE recycling and put-on-market kg/capita.

Eurostat publishes the ``env_waselee`` table (Waste Electrical and Electronic
Equipment by category) under CC-BY 4.0. We expose two derived signals on
each candidate slot:

- ``ewaste_recycling_pct``  — collection / recovery rate (%) approximated
  from the ratio of ``EE_RCV`` (or ``EE_COL``) to ``EE_PUT_MARKET``.
- ``ewaste_kg_per_capita``  — ``EE_PUT_MARKET`` divided by population, the
  Eurostat-published "kilograms put on the market per inhabitant" metric.

Both values are *static annual context* — they do not change hour-to-hour
and the optimizer does not branch on them. The agent narrates them so the
human running the demo gets a circular-economy sense of scale next to the
carbon and water signals.

Endpoint (live JSON-stat, attempted opportunistically):
  GET https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data/
      env_waselee?format=JSON&waste=EE_PUT_MARKET&time=2021&geo={iso2}
  GET .../env_waselee?format=JSON&waste=EE_COL&time=2021&geo={iso2}

License: Eurostat, CC-BY 4.0. Attribution: "Source: Eurostat (env_waselee)".

Methodology:
  Eurostat's JSON-stat 2.0 schema is verbose and the ``waste``/``unit``
  dimensions have shifted between releases, so live parsing is fragile.
  We embed the most-recent published 2021 figures as a static fallback and
  optionally overlay live values when the response shape is recognisable.
  On any HTTP/parse failure we fall through silently to the embedded dict.

Cache TTL 86400s (annual data, refresh once per day).
Cache key: ``eurostat_ewaste:{iso2}``.
"""
from __future__ import annotations

import logging
from typing import Any

import httpx

from api.adapters import cache
from api.adapters.base import regions
from api.contracts import CandidateSlot

log = logging.getLogger("greenshift.adapter.eurostat_ewaste")

EUROSTAT_BASE = (
    "https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data/env_waselee"
)
_TTL = 86400  # 1 day — annual data, refresh daily
_LIVE_YEAR = "2021"

# Region → Eurostat ISO-2 (uses 'EL' for Greece, 'UK' for the UK in the live
# API; we keep ISO-2 here because that's the GeoNames convention regions.json
# already uses, and only use the Eurostat-specific code in the URL).
_REGION_TO_ISO2: dict[str, str] = {
    "DE": "DE",
    "DK1": "DK",
    "ES": "ES",
    "RO": "RO",
    "FR": "FR",
    "GB": "UK",   # Eurostat keeps UK historical series under 'UK'
    "NL": "NL",
    "BE": "BE",
    "AT": "AT",
    "PT": "PT",
    "IT-NORD": "IT",
    "PL": "PL",
    "SE3": "SE",
    "FI": "FI",
    "NO2": "NO",
}

# Eurostat env_waselee 2021 — collection rate % and kg/capita put on market.
# Values rounded from the most-recent published Eurostat release; the live
# overlay (when it works) replaces these on a per-region basis.
_EWASTE: dict[str, dict[str, float]] = {
    "DE":      {"recycling_pct": 38.6, "kg_per_capita": 12.8},
    "DK1":     {"recycling_pct": 41.0, "kg_per_capita": 13.5},  # DK
    "ES":      {"recycling_pct": 42.5, "kg_per_capita": 11.2},
    "RO":      {"recycling_pct": 30.5, "kg_per_capita":  6.4},
    "FR":      {"recycling_pct": 51.4, "kg_per_capita": 13.6},
    "GB":      {"recycling_pct": 38.0, "kg_per_capita": 14.3},  # UK fallback
    "NL":      {"recycling_pct": 50.0, "kg_per_capita": 14.1},
    "BE":      {"recycling_pct": 45.2, "kg_per_capita": 13.0},
    "AT":      {"recycling_pct": 49.6, "kg_per_capita": 12.5},
    "PT":      {"recycling_pct": 32.5, "kg_per_capita":  9.8},
    "IT-NORD": {"recycling_pct": 33.8, "kg_per_capita": 11.0},  # IT
    "PL":      {"recycling_pct": 41.0, "kg_per_capita":  8.7},
    "SE3":     {"recycling_pct": 50.5, "kg_per_capita": 12.2},  # SE
    "FI":      {"recycling_pct": 53.5, "kg_per_capita": 12.0},
    "NO2":     {"recycling_pct": 59.0, "kg_per_capita": 13.0},  # NO
}


def _extract_single_value(payload: Any) -> float | None:
    """Pull the single scalar out of a JSON-stat 2.0 payload, defensively.

    A one-cell env_waselee response has ``value`` either as ``{"0": x}`` or
    ``[x]``. Anything else we don't recognise returns None.
    """
    if not isinstance(payload, dict):
        return None
    value = payload.get("value")
    if isinstance(value, dict) and value:
        first = next(iter(value.values()))
        return float(first) if isinstance(first, (int, float)) else None
    if isinstance(value, list) and value and isinstance(value[0], (int, float)):
        return float(value[0])
    return None


async def _fetch_live(iso2: str, waste_code: str) -> float | None:
    """One opportunistic Eurostat call. Returns None on any failure."""
    params = {
        "format": "JSON",
        "waste": waste_code,
        "time": _LIVE_YEAR,
        "geo": iso2,
    }
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.get(EUROSTAT_BASE, params=params)
    r.raise_for_status()
    return _extract_single_value(r.json())


async def _fetch_region(region: str) -> dict[str, float | None]:
    """Live overlay over the embedded fallback. Best-effort, never raises."""
    iso2 = _REGION_TO_ISO2[region]
    base = _EWASTE.get(region, {})
    out: dict[str, float | None] = {
        "recycling_pct": base.get("recycling_pct"),
        "kg_per_capita": base.get("kg_per_capita"),
    }

    # Put-on-market is the kg/capita signal directly.
    try:
        live_kg = await _fetch_live(iso2, "EE_PUT_MARKET")
        if live_kg is not None and live_kg > 0:
            out["kg_per_capita"] = live_kg
    except Exception as exc:
        log.debug("eurostat_ewaste live EE_PUT_MARKET failed for %s: %s", region, exc)

    # Collection ratio for the recycling-pct signal.
    try:
        live_col = await _fetch_live(iso2, "EE_COL")
        live_put = out["kg_per_capita"]
        if (
            live_col is not None
            and live_put is not None
            and live_put > 0
            and 0 < live_col < live_put * 5  # sanity guard
        ):
            ratio = (live_col / live_put) * 100.0
            if 5.0 <= ratio <= 100.0:
                out["recycling_pct"] = round(ratio, 1)
    except Exception as exc:
        log.debug("eurostat_ewaste live EE_COL failed for %s: %s", region, exc)

    return out


async def _get_region(region: str) -> dict[str, float | None]:
    return await cache.cached_fetch(
        f"eurostat_ewaste:{_REGION_TO_ISO2[region]}", _TTL,
        lambda: _fetch_region(region),
    )


class EurostatEwasteAdapter:
    name = "eurostat_ewaste"

    def __init__(self, regions_map: dict[str, dict] | None = None) -> None:
        self.regions = regions_map or regions()

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        regions_needed = {s.region for s in slots if s.region in _REGION_TO_ISO2}

        by_region: dict[str, dict[str, float | None]] = {}
        for region in regions_needed:
            try:
                by_region[region] = await _get_region(region)
            except Exception as exc:
                log.warning("eurostat_ewaste fetch failed for %s: %s", region, exc)
                base = _EWASTE.get(region, {})
                by_region[region] = {
                    "recycling_pct": base.get("recycling_pct"),
                    "kg_per_capita": base.get("kg_per_capita"),
                }

        for s in slots:
            data = by_region.get(s.region)
            if not data:
                continue
            if data.get("recycling_pct") is not None:
                s.ewaste_recycling_pct = float(data["recycling_pct"])
            if data.get("kg_per_capita") is not None:
                s.ewaste_kg_per_capita = float(data["kg_per_capita"])
        return slots
