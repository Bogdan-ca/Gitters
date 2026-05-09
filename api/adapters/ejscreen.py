"""EPA EJScreen 2.3 adapter — community environmental-burden percentile.

EJScreen 2.3 is EPA's environmental-justice screening tool. It exposes an
EJ Index demographic percentile (state-relative) per census block group via
a public REST broker. We sample at each US grid zone's representative city
and store the percentile on every slot as ``community_burden_percentile``
(0-100, higher = more burdened).

The value is static community context — not used for scheduling, only
narrated by ``/sustainability`` so operators can flag siting decisions that
worsen already-burdened communities.

Source: EPA EJScreen 2.3 (https://www.epa.gov/ejscreen)
Endpoint: https://ejscreen.epa.gov/mapper/ejscreenRESTbroker.aspx
License: U.S. public domain (17 U.S.C. § 105 — works of the federal
government). No attribution required; we still cite EPA EJScreen 2.3.

Broker response shape shifts between 2.x releases, so we walk
``data.main`` / ``data.extras`` / top-level defensively against a ranked
list of candidate percentile keys, with a hardcoded per-region fallback
so the demo always has a value.

Cache TTL 86400s. Cache key: ``ejscreen:{region}``. Only mutates US-* slots.
"""
from __future__ import annotations

import logging
from typing import Any

from api.contracts import CandidateSlot

log = logging.getLogger("greenshift.adapter.ejscreen")

_BROKER = "https://ejscreen.epa.gov/mapper/ejscreenRESTbroker.aspx"
_TTL = 86400  # 1 day — demographic data, refresh daily is generous.

# Static fallback so the demo always has a value even when EPA's broker is
# unreachable from the hackathon venue. Numbers are reasonable centroids
# for each balancing authority's representative metro.
_FALLBACK_PERCENTILE: dict[str, float] = {
    "US-CAL": 70.0,    # CA — high diesel/PM concerns Inland Empire
    "US-TEX": 60.0,    # TX
    "US-NY":  68.0,    # NY metro
    "US-MIDA": 65.0,   # PA-NJ corridor
    "US-NW":  45.0,    # OR/WA
}

# Candidate keys for the EJ Index demographic v2 state percentile. The
# broker has shifted between 2.x releases — try the new name first, then
# fall back. Order matters: first hit wins.
_PERCENTILE_KEYS: tuple[str, ...] = (
    "S_DEMOGIDX2_PCT",       # 2.3 — demographic index v2 (supplemental), state pct
    "S_DEMOGIDX_PCT",        # 2.2 — demographic index v1, state pct
    "S_EJ_INDEX_PCT",        # generic EJ index, state pct
    "S_PM25_PCT",            # tail fallback: PM2.5 percentile
    "S_DEMOGIDX2_PER",       # some 2.3 mirrors use _PER instead of _PCT
    "S_DEMOGIDX_PER",
)


def _walk_for_percentile(payload: Any) -> float | None:
    """Walk the EJScreen response defensively for a state percentile.

    Payload is roughly ``{"data": {"main": {...}, "extras": {...}}}`` but
    the nesting shifts. Try documented spots first, then a recursive walk.
    """
    if not isinstance(payload, dict):
        return None
    candidates: list[Any] = []
    data = payload.get("data")
    if isinstance(data, dict):
        candidates += [data.get("main"), data.get("extras"), data]
    candidates.append(payload)
    for blob in candidates:
        if not isinstance(blob, dict):
            continue
        for key in _PERCENTILE_KEYS:
            pct = _coerce_percentile(blob.get(key))
            if pct is not None:
                return pct
    return _recursive_search(payload)


def _recursive_search(node: Any, depth: int = 0) -> float | None:
    if depth > 6:
        return None
    if isinstance(node, dict):
        for key in _PERCENTILE_KEYS:
            if key in node:
                pct = _coerce_percentile(node[key])
                if pct is not None:
                    return pct
        for v in node.values():
            found = _recursive_search(v, depth + 1)
            if found is not None:
                return found
    elif isinstance(node, list):
        for item in node:
            found = _recursive_search(item, depth + 1)
            if found is not None:
                return found
    return None


def _coerce_percentile(v: Any) -> float | None:
    """Coerce a percentile-shaped value to a 0-100 float, or None.

    EJScreen returns percentiles as int, float, "87", or "87%". Reject
    sentinels (N/A, NULL) and out-of-range values.
    """
    if v is None:
        return None
    if isinstance(v, (int, float)):
        f = float(v)
    elif isinstance(v, str):
        s = v.strip().rstrip("%").strip()
        if not s or s.upper() in {"N/A", "NA", "NULL", "NONE"}:
            return None
        try:
            f = float(s)
        except ValueError:
            return None
    else:
        return None
    return f if 0 <= f <= 100 else None


async def _fetch_percentile(region: str, lat: float, lng: float) -> float | None:
    """Hit the EJScreen broker for one lat/lng; return state percentile."""
    try:
        import httpx  # lazy: missing httpx => silent skip to fallback.
    except Exception:
        return None
    geometry = f'{{"x":{lng},"y":{lat},"spatialReference":{{"wkid":4326}}}}'
    params = {
        "namestr": "", "geometry": geometry, "distance": "1",
        "unit": "9035", "areatype": "", "areaid": "", "f": "pjson",
    }
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.get(_BROKER, params=params)
        r.raise_for_status()
        payload = r.json()
    except Exception as exc:
        log.debug("ejscreen: live fetch failed for %s: %s", region, exc)
        return None
    return _walk_for_percentile(payload)


async def _get_percentile(region: str, lat: float, lng: float) -> float | None:
    # Lazy cache import: a missing DB still lets us fall through to fetch.
    try:
        from api.adapters import cache
        return await cache.cached_fetch(
            f"ejscreen:{region}", _TTL,
            lambda: _fetch_percentile(region, lat, lng),
        )
    except Exception as exc:
        log.debug("ejscreen: cache path failed for %s: %s", region, exc)
        return await _fetch_percentile(region, lat, lng)


class EJScreenAdapter:
    name = "ejscreen"

    def __init__(self, regions_map: dict[str, dict] | None = None) -> None:
        # Lazy import of regions() so import never fails on a missing JSON.
        if regions_map is None:
            try:
                from api.adapters.base import regions
                regions_map = regions()
            except Exception:
                regions_map = {}
        self.regions = regions_map or {}

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        # Only US-* regions are in scope. Anything else is left untouched.
        us_regions = {
            s.region for s in slots
            if s.region in _FALLBACK_PERCENTILE
        }
        if not us_regions:
            return slots

        pct_by_region: dict[str, float | None] = {}
        for region in us_regions:
            meta = self.regions.get(region) or {}
            lat = meta.get("lat")
            lng = meta.get("lng")
            value: float | None = None
            if isinstance(lat, (int, float)) and isinstance(lng, (int, float)):
                try:
                    value = await _get_percentile(region, float(lat), float(lng))
                except Exception as exc:
                    log.debug("ejscreen: %s lookup raised: %s", region, exc)
                    value = None
            if value is None:
                value = _FALLBACK_PERCENTILE.get(region)
            pct_by_region[region] = value

        for s in slots:
            if s.region not in _FALLBACK_PERCENTILE:
                continue
            pct = pct_by_region.get(s.region)
            if pct is None:
                continue
            s.community_burden_percentile = pct
        return slots
