"""Hetzner Cloud server-types adapter (EU-residency cross-cloud signal).

Hetzner exposes a single authenticated endpoint that lists every server
type with full per-location pricing — one HTTP call covers every region we
care about. Used as the EU-resident counterweight to the hyperscaler
on-demand prices.

Auth: ``HETZNER_API_TOKEN`` (Hetzner Cloud API token). If unset the
adapter silent-skips and leaves ``hetzner_price_eur_per_hour=None``.

Target server type: ``cx32`` — 4 vCPU / 8 GB RAM, the closest peer to
m5.large / Standard_D2s_v3 in the Hetzner shared-vCPU lineup.

Hetzner has fewer DCs than AWS/Azure, so we map regions to the nearest
Hetzner location:
- DE  → fsn1 (Falkenstein)
- DK1 → hel1 (Helsinki, closest northern DC)
- ES  → fsn1 (no Iberian DC)
- RO  → fsn1
- FR  → fsn1 (no FR DC)
- GB  → fsn1 (no UK DC)
"""
from __future__ import annotations

import logging
import os
from typing import Any

import httpx

from api.adapters import cache
from api.adapters.base import regions
from api.contracts import CandidateSlot

log = logging.getLogger("greenshift.adapter.hetzner")

_HETZNER_BASE = "https://api.hetzner.cloud/v1/server_types"
_TARGET_SERVER_TYPE = "cx32"  # 4 vCPU, 8 GB — peer of m5.large
_TTL = 86400  # 24h

# GreenShift region → nearest Hetzner location.
_REGION_TO_HETZNER_LOC: dict[str, str] = {
    "DE":  "fsn1",
    "DK1": "hel1",
    "ES":  "fsn1",
    "RO":  "fsn1",
    "FR":  "fsn1",
    "GB":  "fsn1",
}


async def _fetch_server_types(token: str) -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.get(_HETZNER_BASE, headers=headers)
    r.raise_for_status()
    return r.json() or {}


async def _get_server_types(token: str) -> dict[str, Any]:
    return await cache.cached_fetch(
        "hetzner:server_types",
        _TTL,
        lambda: _fetch_server_types(token),
    )


def _price_for_location(payload: dict[str, Any], location: str) -> float | None:
    types = payload.get("server_types", []) or []
    for st in types:
        if not isinstance(st, dict):
            continue
        if st.get("name") != _TARGET_SERVER_TYPE:
            continue
        for p in st.get("prices", []) or []:
            if not isinstance(p, dict):
                continue
            if p.get("location") != location:
                continue
            hourly = (p.get("price_hourly") or {}).get("gross")
            if hourly is None:
                continue
            try:
                return float(hourly)
            except (TypeError, ValueError):
                return None
    return None


class HetznerAdapter:
    name = "hetzner"

    def __init__(self, regions_map: dict[str, dict] | None = None) -> None:
        self.regions = regions_map or regions()

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        token = os.getenv("HETZNER_API_TOKEN")
        if not token:
            log.info("hetzner: HETZNER_API_TOKEN not set — skipping")
            return slots

        try:
            payload = await _get_server_types(token)
        except Exception as exc:
            log.warning("hetzner fetch failed: %s", exc)
            return slots

        # Cache one price per Hetzner location encountered.
        loc_prices: dict[str, float | None] = {}
        for s in slots:
            try:
                loc = _REGION_TO_HETZNER_LOC.get(s.region)
                if not loc:
                    continue
                if loc not in loc_prices:
                    try:
                        loc_prices[loc] = _price_for_location(payload, loc)
                    except Exception as exc:
                        log.warning("hetzner parse failed for %s: %s", loc, exc)
                        loc_prices[loc] = None
                price = loc_prices.get(loc)
                if price is None:
                    continue
                s.hetzner_price_eur_per_hour = price
            except Exception as exc:
                log.warning("hetzner hydrate error for %s: %s", s.region, exc)
                continue
        return slots
