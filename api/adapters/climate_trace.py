"""Climate TRACE v6 adapter — static national emissions context.

Climate TRACE publishes aggregated annual GHG inventories per country, by
sector, in megatonnes CO2e. This adapter pulls the most-recent year's
electricity-generation total per country and stores it on every slot in
that region as ``regional_emissions_inventory_mt``.

The value is *static annual context* — it does not change hour to hour and
it is not used for scheduling decisions. The agent narrates it ("Spain's
grid emits ~50 Mt CO2e/year from electricity") so the human running the
demo has a sense of scale. Losing this source does not degrade scheduling
in any way; the field simply stays ``None``.

Endpoint:
  GET https://api.climatetrace.org/v6/country/emissions/{country_iso3}

No auth required. The v6 response shape may change underneath us; on any
unexpected shape we log a warning, leave the field as None, and continue.

Cache TTL 86400s (annual data, refresh once per day).
Cache key: ``climate_trace:{iso3}:electricity``.
"""
from __future__ import annotations

import logging
from typing import Any

import httpx

from api.adapters import cache
from api.adapters.base import regions
from api.contracts import CandidateSlot

log = logging.getLogger("greenshift.adapter.climate_trace")

CT_BASE = "https://api.climatetrace.org/v6/country/emissions"
_TTL = 86400  # 1 day — annual data, refresh daily

# Region → ISO-3 mapping. Multiple grid zones inside the same country share
# the same national inventory (Italy-North → ITA, all US BAs → USA, every
# Norwegian price area → NOR, etc).
_REGION_TO_ISO3: dict[str, str] = {
    # EU
    "DE": "DEU",
    "DK1": "DNK",
    "ES": "ESP",
    "RO": "ROU",
    "FR": "FRA",
    "GB": "GBR",
    "NL": "NLD",
    "BE": "BEL",
    "AT": "AUT",
    "PT": "PRT",
    "IT-NORD": "ITA",
    "PL": "POL",
    "SE3": "SWE",
    "FI": "FIN",
    "NO2": "NOR",
    # US — all BAs share the national inventory.
    "US-CAL": "USA",
    "US-TEX": "USA",
    "US-NY": "USA",
    "US-MIDA": "USA",
    "US-NW": "USA",
}

# Sector identifiers Climate TRACE uses for power generation. We accept a
# small set because v6 has shifted naming between releases.
_ELECTRICITY_SECTORS = {
    "electricity-generation",
    "electricity",
    "power",
}


async def _fetch_electricity_mt(iso3: str) -> float | None:
    """Return the most-recent year's electricity-sector total emissions in Mt.

    The v6 payload is documented as a list of records keyed by year and
    sector but the actual shape has wobbled between releases, so we walk
    the response defensively. Any unexpected shape returns None and the
    caller logs once.
    """
    url = f"{CT_BASE}/{iso3}"
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.get(url)
    r.raise_for_status()
    payload: Any = r.json()

    # Normalise to a list of records. Some v6 endpoints return the list
    # directly; others wrap it in {"data": [...]} or key it by ISO code.
    records: list[dict[str, Any]]
    if isinstance(payload, list):
        records = [r for r in payload if isinstance(r, dict)]
    elif isinstance(payload, dict):
        if isinstance(payload.get("data"), list):
            records = [r for r in payload["data"] if isinstance(r, dict)]
        elif isinstance(payload.get(iso3), list):
            records = [r for r in payload[iso3] if isinstance(r, dict)]
        else:
            # Single dict record — wrap it.
            records = [payload]
    else:
        log.warning("climate_trace unexpected payload type for %s: %s", iso3, type(payload))
        return None

    if not records:
        return None

    # Find the most-recent year present in the data, so we don't accidentally
    # sum an old year alongside a newer one.
    years = [r.get("year") for r in records if isinstance(r.get("year"), (int, float, str))]
    try:
        latest_year = max(int(y) for y in years if y is not None)
    except (ValueError, TypeError):
        latest_year = None

    total_t: float = 0.0
    matched = 0
    for rec in records:
        sector = (rec.get("sector") or rec.get("subsector") or "").lower()
        if sector not in _ELECTRICITY_SECTORS:
            continue
        if latest_year is not None:
            try:
                if int(rec.get("year")) != latest_year:
                    continue
            except (ValueError, TypeError):
                continue
        # Climate TRACE reports tonnes (CO2e) on the ``emissions`` /
        # ``co2e_100yr`` / ``value`` fields depending on the endpoint.
        for k in ("emissions", "co2e_100yr", "co2e", "value"):
            v = rec.get(k)
            if isinstance(v, (int, float)):
                total_t += float(v)
                matched += 1
                break

    if matched == 0:
        log.warning("climate_trace no electricity-sector rows for %s", iso3)
        return None

    # Convert tonnes → megatonnes.
    return total_t / 1_000_000.0


async def _get_electricity_mt(iso3: str) -> float | None:
    return await cache.cached_fetch(
        f"climate_trace:{iso3}:electricity", _TTL,
        lambda: _fetch_electricity_mt(iso3),
    )


class ClimateTRACEAdapter:
    name = "climate_trace"

    # Process-wide kill switch. Climate TRACE's v6 endpoint has been moved /
    # removed before; once we see a 404 (or any auth-style 4xx) on any
    # country, every subsequent country call will fail the same way. Flip
    # this to True after the first such failure so the rest of the seed /
    # hydrate cycle skips the adapter instead of spamming a 404 per slot.
    _disabled: bool = False

    def __init__(self, regions_map: dict[str, dict] | None = None) -> None:
        self.regions = regions_map or regions()

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        if ClimateTRACEAdapter._disabled:
            return slots

        regions_needed = {s.region for s in slots if s.region in _REGION_TO_ISO3}

        mt_by_region: dict[str, float | None] = {}
        for region in regions_needed:
            iso3 = _REGION_TO_ISO3[region]
            try:
                mt_by_region[region] = await _get_electricity_mt(iso3)
            except httpx.HTTPStatusError as exc:
                # 4xx on the country endpoint means the upstream URL shape
                # changed — every region will fail the same way. Disable
                # the adapter for the rest of the process and bail.
                if 400 <= exc.response.status_code < 500:
                    log.warning(
                        "climate_trace disabled for this process: %s on %s",
                        exc.response.status_code, exc.request.url,
                    )
                    ClimateTRACEAdapter._disabled = True
                    return slots
                log.warning("climate_trace fetch failed for %s (%s): %s", region, iso3, exc)
                mt_by_region[region] = None
            except Exception as exc:
                log.warning("climate_trace fetch failed for %s (%s): %s", region, iso3, exc)
                mt_by_region[region] = None

        for s in slots:
            mt = mt_by_region.get(s.region)
            if mt is None:
                continue
            s.regional_emissions_inventory_mt = mt
        return slots
