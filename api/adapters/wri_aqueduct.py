"""WRI Aqueduct 4.0 adapter — baseline annual water-stress context per region.

WRI's Aqueduct 4.0 dataset publishes a Baseline Water Stress (BWS) score
on a 0-5 scale (the ratio of total water withdrawals to available renewable
supplies, normalised). We hit the public ArcGIS Feature Service for the
``Aqueduct40_waterrisk_download_v_4_0`` layer, do a point-in-polygon query
at the region's lat/lng, and store the score + a categorical label on
every slot in that region.

This is *static regional context* — the underlying data is annual and
shared across all hours; it does not affect scheduling. The agent narrates
it ("Spain sits at high baseline water stress, ~3.6") so the human running
the demo understands the local water footprint context. Losing this source
does not degrade scheduling; the fields simply stay None / "".

Endpoint:
  GET https://services9.arcgis.com/weJ1QsnbMYJlCHdG/arcgis/rest/services/
      Aqueduct40_waterrisk_download_v_4_0/FeatureServer/2/query

No auth required. The remote service is occasionally flaky / rate-limited,
so on any failure (network error, empty feature set, unexpected shape) we
fall back to an embedded country-level prior dict, log a warning, and
continue. Fields populated:
  * ``water_stress_score`` (float, 0-5, WRI BWS)
  * ``water_stress_label``  (one of: low, low-medium, medium-high, high,
                              extremely high)

License: WRI Aqueduct data is published under CC-BY 4.0. Attribution:
"World Resources Institute — Aqueduct 4.0 Water Risk Atlas".

Cache TTL 2592000s (30 days — annual data, refresh monthly).
Cache key: ``wri_aqueduct:{region}``.
"""
from __future__ import annotations

import logging
from typing import Any

from api.adapters import cache
from api.adapters.base import regions
from api.contracts import CandidateSlot

log = logging.getLogger("greenshift.adapter.wri_aqueduct")

ARCGIS_URL = (
    "https://services9.arcgis.com/weJ1QsnbMYJlCHdG/arcgis/rest/services/"
    "Aqueduct40_waterrisk_download_v_4_0/FeatureServer/2/query"
)
_TTL = 2592000  # 30 days — baseline annual data, refresh monthly

# Country-level priors used when the live ArcGIS query fails or returns no
# features. Values are approximate WRI Aqueduct 4.0 BWS scores for the
# region's central population area.
_FALLBACK: dict[str, tuple[float, str]] = {
    "DE": (1.8, "low-medium"), "DK1": (1.4, "low-medium"), "ES": (3.6, "high"),
    "RO": (2.0, "medium-high"), "FR": (2.1, "medium-high"), "GB": (1.7, "low-medium"),
    "NL": (2.5, "medium-high"), "BE": (3.0, "high"), "AT": (1.0, "low-medium"),
    "PT": (3.2, "high"), "IT-NORD": (2.6, "medium-high"), "PL": (2.3, "medium-high"),
    "SE3": (0.5, "low"), "FI": (0.4, "low"), "NO2": (0.3, "low"),
    "US-CAL": (4.1, "extremely high"), "US-TEX": (3.4, "high"),
    "US-NY": (2.0, "medium-high"), "US-MIDA": (2.2, "medium-high"),
    "US-NW": (1.6, "low-medium"),
}


def _label_for_score(score: float) -> str:
    """Map a numeric BWS score (0-5) to its categorical label."""
    if score < 1:
        return "low"
    if score < 2:
        return "low-medium"
    if score < 3:
        return "medium-high"
    if score < 4:
        return "high"
    return "extremely high"


async def _fetch_arcgis(lat: float, lng: float) -> tuple[float, str] | None:
    """Hit the live Aqueduct ArcGIS REST endpoint at (lng, lat).

    Returns (score, label) on success, or None if the response has no
    features or an unexpected shape. Network errors are raised so the
    caller can swallow them uniformly.
    """
    import httpx  # lazy — keeps import cost off the cold path if unused

    params = {
        "where": "1=1",
        "geometry": f"{lng},{lat}",
        "geometryType": "esriGeometryPoint",
        "inSR": "4326",
        "spatialRel": "esriSpatialRelIntersects",
        "outFields": "bws_score,bws_label",
        "returnGeometry": "false",
        "f": "json",
    }
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.get(ARCGIS_URL, params=params)
    r.raise_for_status()
    payload: Any = r.json()

    if not isinstance(payload, dict):
        log.warning("wri_aqueduct unexpected payload type: %s", type(payload))
        return None

    features = payload.get("features")
    if not isinstance(features, list) or not features:
        return None

    attrs = features[0].get("attributes") if isinstance(features[0], dict) else None
    if not isinstance(attrs, dict):
        return None

    raw_score = attrs.get("bws_score")
    if not isinstance(raw_score, (int, float)):
        return None
    score = float(raw_score)
    # Clamp into the documented 0-5 BWS range so a malformed -9999 sentinel
    # doesn't poison the downstream label.
    if score < 0 or score > 5:
        return None

    raw_label = attrs.get("bws_label")
    label = raw_label.lower() if isinstance(raw_label, str) and raw_label else _label_for_score(score)
    return score, label


async def _get_water_stress(region: str, lat: float, lng: float) -> tuple[float, str] | None:
    """Cached wrapper: try ArcGIS, fall back to embedded prior on failure."""
    async def fetcher() -> tuple[float, str] | None:
        try:
            live = await _fetch_arcgis(lat, lng)
        except Exception as exc:
            log.warning("wri_aqueduct live fetch failed for %s: %s", region, exc)
            live = None
        if live is not None:
            return live
        prior = _FALLBACK.get(region)
        if prior is None:
            return None
        return prior

    cached = await cache.cached_fetch(
        f"wri_aqueduct:{region}", _TTL, fetcher,
    )
    # ``cached_fetch`` round-trips through JSON, so a tuple comes back as a
    # 2-element list. Normalise either shape.
    if cached is None:
        return None
    if isinstance(cached, (list, tuple)) and len(cached) == 2:
        score, label = cached
        if isinstance(score, (int, float)) and isinstance(label, str):
            return float(score), label
    return None


class WRIAqueductAdapter:
    name = "wri_aqueduct"

    def __init__(self, regions_map: dict[str, dict] | None = None) -> None:
        self.regions = regions_map or regions()

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        regions_needed = {s.region for s in slots if s.region in self.regions}

        # Seed every slot with the embedded country prior up front, BEFORE any
        # await. The /sustainability endpoint caps each adapter at a few
        # seconds (GREENSHIFT_SUSTAIN_PER_ADAPTER_S); the cancellation raises
        # CancelledError inside whichever ArcGIS await is in flight and skips
        # the post-loop write below. Pre-seeding keeps the card populated
        # with a country-realistic value even when the live fetch is killed.
        result_by_region: dict[str, tuple[float, str] | None] = {
            region: _FALLBACK.get(region) for region in regions_needed
        }
        for s in slots:
            res = result_by_region.get(s.region)
            if res is None:
                continue
            score, label = res
            s.water_stress_score = score
            s.water_stress_label = label

        # Best-effort upgrade to live ArcGIS values. Anything we don't manage
        # to fetch before the per-adapter budget expires keeps the seeded
        # fallback. Catch CancelledError explicitly so a budget timeout
        # doesn't lose any per-region upgrades already applied.
        import asyncio as _asyncio
        for region in regions_needed:
            meta = self.regions.get(region) or {}
            lat = meta.get("lat")
            lng = meta.get("lng")
            if not isinstance(lat, (int, float)) or not isinstance(lng, (int, float)):
                continue
            try:
                live = await _get_water_stress(region, float(lat), float(lng))
            except _asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("wri_aqueduct hydrate failed for %s: %s", region, exc)
                continue
            if live is None:
                continue
            score, label = live
            for s in slots:
                if s.region == region:
                    s.water_stress_score = score
                    s.water_stress_label = label
        return slots
