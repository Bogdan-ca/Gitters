"""CSO Ireland DCM01 — Data-centre share of metered electricity (Ireland).

Ireland's Central Statistics Office publishes DCM01 ("Metered Electricity
Consumption by Data Centres"), giving the data-centre sector's share of
total metered electricity per quarter. The latest release reports ~21%,
the highest of any reporting jurisdiction. We surface that figure on
every GB slot's ``regulatory_disclosures`` list as adjacent DC-density
context: Ireland sits next door on the same EU regulatory arc, and is
the cautionary tale that EU DC-siting policy references.

The adapter writes no numerical CandidateSlot field. ``regions.json`` has
no IE entry today; rather than invent one, we attach the figure as a
narrative disclosure string. Other regions are untouched.

Endpoint:
  https://ws.cso.ie/public/api.restful/PxStat.Data.Cube_API.ReadDataset/DCM01/JSON-stat/2.0/en

No auth. Response is JSON-stat 2.0; we walk it defensively to find the
most-recent quarter where consumer == "Data Centres" and the statistic
is the percentage indicator. On any failure we fall back to 21.0 (CSO
DCM01, 2023 release).

License: CSO Open Data, CC-BY 4.0
  https://www.cso.ie/en/aboutus/lgdp/csoopendatapolicies/

Cache TTL 86400s. Cache key: ``cso_ireland_dcm01:latest_pct``.
"""
from __future__ import annotations

import logging
from typing import Any

from api.contracts import CandidateSlot

log = logging.getLogger("greenshift.adapter.cso_ireland_dcm01")

CSO_URL = (
    "https://ws.cso.ie/public/api.restful/PxStat.Data.Cube_API.ReadDataset"
    "/DCM01/JSON-stat/2.0/en"
)
_TTL = 86400
_CACHE_KEY = "cso_ireland_dcm01:latest_pct"
_FALLBACK_PCT = 21.0  # CSO DCM01, 2023 release

# Substring matches for JSON-stat dimension labels (CSO retitles between releases).
_CONSUMER_KEYS = ("type of consumer", "consumer")
_STATISTIC_KEYS = ("statistic", "indicator")
_TIME_KEYS = ("quarter", "time", "period")
_DC_TOKENS = ("data centre", "data center")
_PCT_TOKENS = ("percentage", "% of", "share")


def _find_dim(dims: dict[str, Any], keys: tuple[str, ...]) -> str | None:
    for dim_id, dim in dims.items():
        label = (dim.get("label") or dim_id or "").lower()
        if any(k in label for k in keys):
            return dim_id
    return None


def _index_map(dim: dict[str, Any]) -> dict[str, int]:
    idx = (dim.get("category", {}) or {}).get("index", {}) or {}
    if isinstance(idx, list):
        return {code: pos for pos, code in enumerate(idx)}
    return {k: v for k, v in idx.items() if isinstance(v, int)}


def _category_index(dim: dict[str, Any], tokens: tuple[str, ...]) -> int | None:
    labels = (dim.get("category", {}) or {}).get("label", {}) or {}
    idx_map = _index_map(dim)
    for code, lbl in labels.items():
        if any(t in (lbl or "").lower() for t in tokens):
            pos = idx_map.get(code)
            if isinstance(pos, int):
                return pos
    return None


def _latest_time_index(dim: dict[str, Any]) -> int | None:
    idx_map = _index_map(dim)
    if not idx_map:
        return None
    return idx_map.get(max(idx_map.keys()))


async def _fetch_latest_pct() -> float | None:
    """One GET to CSO PxStat. Walk JSON-stat defensively. None on failure."""
    import httpx  # lazy

    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.get(CSO_URL)
    r.raise_for_status()
    payload: Any = r.json()

    if not isinstance(payload, dict):
        return None
    dims = payload.get("dimension")
    values = payload.get("value")
    ids = payload.get("id") or (list(dims.keys()) if isinstance(dims, dict) else None)
    sizes = payload.get("size")
    if not (isinstance(dims, dict) and values is not None and isinstance(ids, list)):
        return None
    if not (isinstance(sizes, list) and len(sizes) == len(ids)):
        return None

    consumer_id = _find_dim(dims, _CONSUMER_KEYS)
    statistic_id = _find_dim(dims, _STATISTIC_KEYS)
    time_id = _find_dim(dims, _TIME_KEYS)
    if not (consumer_id and statistic_id and time_id):
        return None

    dc_pos = _category_index(dims[consumer_id], _DC_TOKENS)
    pct_pos = _category_index(dims[statistic_id], _PCT_TOKENS)
    time_pos = _latest_time_index(dims[time_id])
    if dc_pos is None or pct_pos is None or time_pos is None:
        return None

    coords: list[int] = []
    for dim_id, size in zip(ids, sizes):
        if dim_id == consumer_id:
            pos = dc_pos
        elif dim_id == statistic_id:
            pos = pct_pos
        elif dim_id == time_id:
            pos = time_pos
        else:
            pos = 0  # single-category extra dim (e.g. unit)
        if pos >= size:
            return None
        coords.append(pos)

    flat = 0
    stride = 1
    for pos, size in zip(reversed(coords), reversed(sizes)):
        flat += pos * stride
        stride *= size

    if isinstance(values, list):
        v = values[flat] if flat < len(values) else None
    elif isinstance(values, dict):
        v = values.get(str(flat))
    else:
        v = None

    return float(v) if isinstance(v, (int, float)) else None


async def _get_latest_pct() -> float:
    from api.adapters import cache  # lazy

    try:
        cached = await cache.get(_CACHE_KEY, _TTL)
        if isinstance(cached, (int, float)):
            return float(cached)
    except Exception:
        pass

    try:
        pct = await _fetch_latest_pct()
    except httpx.HTTPStatusError as exc:
        # CSO's PxStat URL has been moved before; once we see a 4xx the
        # whole endpoint is dead for this process. Cache the fallback
        # under the long TTL so we stop retrying.
        if 400 <= exc.response.status_code < 500:
            log.warning(
                "cso_ireland_dcm01 disabled (%s on %s) — using fallback",
                exc.response.status_code, exc.request.url,
            )
            pct = None
        else:
            log.warning("cso_ireland_dcm01 fetch failed: %s", exc)
            pct = None
    except Exception as exc:
        log.warning("cso_ireland_dcm01 fetch failed: %s", exc)
        pct = None

    if pct is None:
        pct = _FALLBACK_PCT

    try:
        await cache.set(_CACHE_KEY, pct)
    except Exception:
        pass
    return pct


class CSOIrelandDCM01Adapter:
    name = "cso_ireland_dcm01"

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        gb_slots = [s for s in slots if s.region == "GB"]
        if not gb_slots:
            return slots

        try:
            pct = await _get_latest_pct()
        except Exception as exc:
            log.warning("cso_ireland_dcm01 unexpected error: %s", exc)
            return slots

        note = f"Ireland DC sector = {pct:.1f}% of metered electricity (CSO DCM01)"
        for s in gb_slots:
            s.regulatory_disclosures = list(s.regulatory_disclosures) + [note]
        return slots
