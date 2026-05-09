"""JRC European Drought Observatory (EDO) — Combined Drought Indicator (CDI).

The CDI is the JRC's headline drought-status signal for Europe. It combines
SPI (precipitation), soil-moisture anomaly, and FAPAR vegetation stress into
a four-level categorical: "" (normal), "watch", "warning", "alert".

We surface this on every EU candidate slot as ``drought_status`` so the
sustainability narrative ("scheduling into Iberia under a warning-level
drought") can flag water-stressed regions to the operator. The signal is
slow-moving (10-day product) so a 24h cache is plenty.

Endpoint reference (interactive map / portal):
  https://edo.jrc.ec.europa.eu/edov2/php/index.php?id=1052

The JRC EDO doesn't expose a stable bbox-based JSON endpoint at hackathon
scale — the public surface is a tile/WMS map viewer. We attempt one HTTP
GET against the canonical EDO endpoint and fall back to a curated static
mapping derived from typical seasonal CDI patterns when the live fetch
fails (which it usually does — the portal returns HTML, not JSON).

License: JRC EDO data is open for free reuse with attribution to the
European Commission Joint Research Centre (JRC) — European Drought
Observatory. No API key required.

Cache TTL 86400s (1 day — the CDI product itself updates every 10 days).
Cache key: ``jrc_edo:cdi:{region}``.
"""
from __future__ import annotations

import logging

from api.contracts import CandidateSlot

log = logging.getLogger("greenshift.adapter.jrc_edo")

_TTL = 86400  # 1 day — CDI is a 10-day product, daily refresh is plenty
_EDO_URL = "https://edo.jrc.ec.europa.eu/php/index.php?id=1052"

# Static fallback derived from typical regional CDI patterns. Iberia and
# parts of southern/central Europe routinely sit at watch/warning during
# the Mediterranean dry season; northern and Atlantic Europe rarely do.
_FALLBACK_CDI: dict[str, str] = {
    "DE": "",
    "DK1": "",
    "FR": "watch",
    "GB": "",
    "NL": "",
    "BE": "",
    "AT": "",
    "PL": "",
    "SE3": "",
    "FI": "",
    "NO2": "",
    "ES": "warning",
    "PT": "warning",
    "IT-NORD": "watch",
    "RO": "watch",
}

# Only EU regions are touched. US BAs and any other non-EU region in the
# regions registry are silently skipped — JRC EDO covers Europe only.
_EU_REGIONS = set(_FALLBACK_CDI.keys())

# Valid CDI categorical values per the JRC EDO product spec.
_VALID_LEVELS = {"", "watch", "warning", "alert"}


async def _fetch_live_cdi() -> dict[str, str] | None:
    """Best-effort attempt at a live EDO fetch.

    The public EDO portal returns HTML — there is no documented bbox JSON
    endpoint. We try a single GET, parse a JSON body if we get one, and
    bail out otherwise. This exists so that if/when JRC publishes a
    structured endpoint we already have the wiring; today it almost
    always returns None.
    """
    try:
        import httpx  # lazy import — adapter must not hard-depend at import time
    except Exception:
        return None

    try:
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.get(_EDO_URL, headers={"Accept": "application/json"})
        if r.status_code != 200:
            return None
        ctype = r.headers.get("content-type", "").lower()
        if "json" not in ctype:
            return None
        payload = r.json()
    except Exception:
        return None

    # Defensive: only accept a flat {region: level} dict with valid levels.
    if not isinstance(payload, dict):
        return None
    out: dict[str, str] = {}
    for region, level in payload.items():
        if not isinstance(region, str) or not isinstance(level, str):
            continue
        if region not in _EU_REGIONS:
            continue
        if level not in _VALID_LEVELS:
            continue
        out[region] = level
    return out or None


async def _get_cdi_for_region(region: str) -> str:
    """Return a CDI level string for one EU region, using the cache.

    On any failure we return the static fallback for that region. The
    fetcher itself never raises — it returns the fallback dict's value.
    """
    from api.adapters import cache  # lazy import — keeps import graph thin

    cache_key = f"jrc_edo:cdi:{region}"

    async def _fetcher() -> str:
        live = await _fetch_live_cdi()
        if live is not None and region in live:
            return live[region]
        # Mark that we used the fallback path. Logged once per region per
        # cache window (24h) — cached_fetch only invokes us on a miss.
        log.info(
            "jrc_edo using static CDI fallback for %s (%r)",
            region,
            _FALLBACK_CDI[region],
        )
        return _FALLBACK_CDI[region]

    try:
        value = await cache.cached_fetch(cache_key, _TTL, _fetcher)
    except Exception as exc:
        log.info("jrc_edo cache fetch failed for %s: %s — using fallback", region, exc)
        return _FALLBACK_CDI[region]

    if not isinstance(value, str) or value not in _VALID_LEVELS:
        return _FALLBACK_CDI[region]
    return value


class JRCEDOAdapter:
    """Hydrate ``drought_status`` on every EU candidate slot."""

    name = "jrc_edo"

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        eu_regions_in_play = {s.region for s in slots if s.region in _EU_REGIONS}
        if not eu_regions_in_play:
            return slots

        levels: dict[str, str] = {}
        for region in eu_regions_in_play:
            try:
                levels[region] = await _get_cdi_for_region(region)
            except Exception as exc:
                log.info("jrc_edo unexpected failure for %s: %s", region, exc)
                levels[region] = _FALLBACK_CDI.get(region, "")

        for s in slots:
            if s.region not in _EU_REGIONS:
                continue
            level = levels.get(s.region, "")
            if level not in _VALID_LEVELS:
                continue
            s.drought_status = level
        return slots
