"""World Bank Open Data adapter — country-level renewable electricity share.

The World Bank publishes the indicator EG.ELC.RNEW.ZS ("renewable
electricity output, % of total"). This adapter pulls the most-recent
non-null value per country and stores it on every slot in that region as
``country_renewable_share_pct``.

The value is *static annual context* — it does not change hour to hour
and the optimizer does not use it for scheduling. The /sustainability
endpoint surfaces it so the human running the demo sees a country-level
fallback when zone-level mix data is unavailable. Losing this source does
not degrade scheduling in any way; the field simply stays ``None``.

Endpoint:
  GET https://api.worldbank.org/v2/country/{ISO2}/indicator/EG.ELC.RNEW.ZS
      ?format=json&date=2018:2023&per_page=10

No auth required. License: CC-BY 4.0
(https://datacatalog.worldbank.org/public-licenses#cc-by). The v2 response
shape is ``[meta, [records...]]``; on any unexpected shape we log a
warning, leave the field as None, and continue.

Cache TTL 86400s (annual data, refresh once per day).
Cache key: ``world_bank:rnew:{iso2}``.
"""
from __future__ import annotations

import logging
from typing import Any

from api.adapters import cache
from api.adapters.base import regions
from api.contracts import CandidateSlot

log = logging.getLogger("greenshift.adapter.world_bank")

WB_BASE = "https://api.worldbank.org/v2/country"
WB_INDICATOR = "EG.ELC.RNEW.ZS"
_TTL = 86400  # 1 day — annual data, refresh daily

# Region → ISO-2 mapping. Multiple grid zones inside the same country share
# the same national renewable share (Italy-North → IT, all US BAs → US,
# every Norwegian price area → NO, etc).
_REGION_TO_ISO2: dict[str, str] = {
    "DE": "DE", "DK1": "DK", "ES": "ES", "RO": "RO", "FR": "FR", "GB": "GB",
    "NL": "NL", "BE": "BE", "AT": "AT", "PT": "PT", "IT-NORD": "IT", "PL": "PL",
    "SE3": "SE", "FI": "FI", "NO2": "NO",
    "US-CAL": "US", "US-TEX": "US", "US-NY": "US", "US-MIDA": "US", "US-NW": "US",
}


async def _fetch_renewable_share(iso2: str) -> float | None:
    """Return the most-recent non-null EG.ELC.RNEW.ZS value for ``iso2``.

    The v2 payload is documented as ``[meta, [records...]]`` but we walk
    it defensively: any unexpected shape returns None and the caller logs
    once. Records arrive newest-first; we still scan and pick the highest
    ``date`` with a non-null ``value`` so we don't depend on ordering.
    """
    # Lazy import — keeps the module import cheap and the silent-skip
    # behaviour intact when httpx isn't available in some thin environments.
    import httpx

    url = (
        f"{WB_BASE}/{iso2}/indicator/{WB_INDICATOR}"
        f"?format=json&date=2018:2023&per_page=10"
    )
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.get(url)
    r.raise_for_status()
    payload: Any = r.json()

    if not isinstance(payload, list) or len(payload) < 2:
        log.warning("world_bank unexpected payload shape for %s", iso2)
        return None

    records = payload[1]
    if not isinstance(records, list) or not records:
        return None

    best_year: int | None = None
    best_value: float | None = None
    for rec in records:
        if not isinstance(rec, dict):
            continue
        v = rec.get("value")
        if not isinstance(v, (int, float)):
            continue
        try:
            year = int(rec.get("date"))
        except (TypeError, ValueError):
            continue
        if best_year is None or year > best_year:
            best_year = year
            best_value = float(v)

    if best_value is None:
        log.warning("world_bank no non-null EG.ELC.RNEW.ZS for %s", iso2)
        return None

    # Clamp to the documented 0..100 range; the indicator has occasionally
    # been reported as a fraction in the past and we don't want to feed a
    # 0.42 into a percentage field.
    if best_value <= 1.0:
        best_value *= 100.0
    return max(0.0, min(100.0, best_value))


async def _get_renewable_share(iso2: str) -> float | None:
    return await cache.cached_fetch(
        f"world_bank:rnew:{iso2}", _TTL,
        lambda: _fetch_renewable_share(iso2),
    )


class WorldBankAdapter:
    name = "world_bank"

    def __init__(self, regions_map: dict[str, dict] | None = None) -> None:
        self.regions = regions_map or regions()

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        regions_needed = {s.region for s in slots if s.region in _REGION_TO_ISO2}

        # Fetch each unique ISO2 once, then fan out to every slot in that
        # region. Multiple regions can share an ISO2 (every US BA → "US")
        # so we collapse to a per-ISO2 set first to avoid duplicate fetches.
        iso2s_needed = {_REGION_TO_ISO2[r] for r in regions_needed}
        share_by_iso2: dict[str, float | None] = {}
        for iso2 in iso2s_needed:
            try:
                share_by_iso2[iso2] = await _get_renewable_share(iso2)
            except Exception as exc:
                log.warning("world_bank fetch failed for %s: %s", iso2, exc)
                share_by_iso2[iso2] = None

        for s in slots:
            iso2 = _REGION_TO_ISO2.get(s.region)
            if iso2 is None:
                continue
            share = share_by_iso2.get(iso2)
            if share is None:
                continue
            s.country_renewable_share_pct = share
        return slots
