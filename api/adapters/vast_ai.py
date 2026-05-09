"""Vast.ai bulk-search GPU spot pricing adapter.

API: ``GET https://console.vast.ai/api/v0/bundles/?q={json}`` returns the live
list of rentable offers. We filter for verified, rentable RTX 4090 listings in
the EU (DE/FR/ES/RO/DK/GB) and group by geolocation country, taking the
minimum ``dph_total`` (USD/hour) per country.

Auth: ``Authorization: Bearer ${VAST_AI_API_KEY}``. If the env var is unset we
silent-skip — Vast is one of three competing GPU price providers and the
optimizer is happy with whichever subset is configured.

Fields populated on each ``CandidateSlot``:
  - ``gpu_spot_price_usd_per_hour``
  - ``gpu_provider`` set to ``"vast_ai"``
  - ``gpu_model`` set to ``"RTX 4090"``

We only write these when the slot's existing ``gpu_spot_price_usd_per_hour``
is ``None`` or when our price is strictly lower (cheapest-of-three wins).

Failure mode: ``hydrate()`` never raises. Any exception per provider is logged
and the affected slots simply keep whatever (if anything) prior adapters wrote.
"""
from __future__ import annotations

import json
import logging
import os
from typing import Any

import httpx

from api.adapters import cache
from api.adapters.base import regions
from api.contracts import CandidateSlot

log = logging.getLogger("greenshift.adapter.vast_ai")

VAST_BASE = "https://console.vast.ai/api/v0/bundles/"
GPU_NAME = "RTX_4090"          # Vast's identifier (underscored)
GPU_DISPLAY = "RTX 4090"       # what we record in slot.gpu_model
EU_COUNTRIES = ["DE", "FR", "ES", "RO", "DK", "GB"]
_TTL = 900  # 15 minutes — spot market moves fast
_CACHE_KEY = "vast_ai:rtx4090:eu"

# region code -> ISO country code used by Vast geolocation
_REGION_TO_COUNTRY = {
    "DE": "DE",
    "DK1": "DK",
    "ES": "ES",
    "RO": "RO",
    "FR": "FR",
    "GB": "GB",
}


async def _fetch_offers() -> dict[str, float]:
    api_key = os.environ.get("VAST_AI_API_KEY")
    if not api_key:
        return {}
    query = {
        "gpu_name": GPU_NAME,
        "geolocation": EU_COUNTRIES,
        "verified": {"eq": True},
        "rentable": {"eq": True},
        "type": "ask",
        "order": [["dph_total", "asc"]],
    }
    headers = {"Authorization": f"Bearer {api_key}"}
    params = {"q": json.dumps(query)}
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.get(VAST_BASE, params=params, headers=headers)
    r.raise_for_status()
    payload: dict[str, Any] = r.json()
    offers = payload.get("offers", []) or []
    by_country: dict[str, float] = {}
    for offer in offers:
        country = offer.get("geolocation")
        dph = offer.get("dph_total")
        if not country or dph is None:
            continue
        try:
            price = float(dph)
        except (TypeError, ValueError):
            continue
        prev = by_country.get(country)
        if prev is None or price < prev:
            by_country[country] = price
    return by_country


async def _get_prices() -> dict[str, float]:
    return await cache.cached_fetch(_CACHE_KEY, _TTL, _fetch_offers)


class VastAIAdapter:
    name = "vast_ai"

    def __init__(self, regions_map: dict[str, dict] | None = None) -> None:
        self.regions = regions_map or regions()

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        if not os.environ.get("VAST_AI_API_KEY"):
            return slots
        try:
            prices = await _get_prices() or {}
        except Exception as exc:
            log.warning("vast_ai fetch failed: %s", exc)
            return slots

        for s in slots:
            country = _REGION_TO_COUNTRY.get(s.region)
            if country is None:
                continue
            price = prices.get(country)
            if price is None:
                continue
            if s.gpu_spot_price_usd_per_hour is None or price < s.gpu_spot_price_usd_per_hour:
                s.gpu_spot_price_usd_per_hour = price
                s.gpu_provider = "vast_ai"
                s.gpu_model = GPU_DISPLAY
        return slots
