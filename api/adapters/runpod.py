"""RunPod GPU spot pricing adapter.

API: GraphQL at ``POST https://api.runpod.io/graphql`` — we issue a single
``gpuTypes`` query and pick the entry whose ``displayName`` contains the
configured GPU model (default ``RTX 4090``, defined as a constant at the top
so it is easy to change).

The bulk pricing query does not expose per-region prices. RunPod publishes a
single global "lowest" price per GPU type, so we broadcast that price to every
EU candidate slot. This is documented here so reviewers know the price column
is region-agnostic for this provider.

Auth: ``Authorization: Bearer ${RUNPOD_API_KEY}`` (instant signup). If the
env var is unset we silent-skip.

Fields populated on each ``CandidateSlot``:
  - ``gpu_spot_price_usd_per_hour`` <- ``lowestPrice.minimumBidPrice``
  - ``gpu_provider`` set to ``"runpod"``
  - ``gpu_model`` set to ``"RTX 4090"``

We only write these when the slot's existing ``gpu_spot_price_usd_per_hour``
is ``None`` or when our price is strictly lower (cheapest-of-three wins).

Failure mode: ``hydrate()`` never raises. Any exception is logged and the
slots are returned unmodified.
"""
from __future__ import annotations

import logging
import os
from typing import Any

import httpx

from api.adapters import cache
from api.adapters.base import regions
from api.contracts import CandidateSlot

log = logging.getLogger("greenshift.adapter.runpod")

RUNPOD_BASE = "https://api.runpod.io/graphql"
GPU_MATCH = "RTX 4090"      # substring match against displayName
GPU_DISPLAY = "RTX 4090"
_TTL = 900
_CACHE_KEY = "runpod:rtx4090"

_QUERY = """query {
  gpuTypes {
    id
    displayName
    lowestPrice(input: { gpuCount: 1 }) {
      uninterruptablePrice
      minimumBidPrice
    }
  }
}"""


async def _fetch_price() -> float | None:
    api_key = os.environ.get("RUNPOD_API_KEY")
    if not api_key:
        return None
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    body = {"query": _QUERY}
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.post(RUNPOD_BASE, json=body, headers=headers)
    r.raise_for_status()
    payload: dict[str, Any] = r.json()
    data = (payload or {}).get("data") or {}
    gpu_types = data.get("gpuTypes") or []
    best: float | None = None
    for gt in gpu_types:
        name = (gt.get("displayName") or "")
        if GPU_MATCH not in name:
            continue
        lowest = gt.get("lowestPrice") or {}
        bid = lowest.get("minimumBidPrice")
        if bid is None:
            continue
        try:
            price = float(bid)
        except (TypeError, ValueError):
            continue
        if price <= 0:
            continue
        if best is None or price < best:
            best = price
    return best


async def _get_price() -> float | None:
    return await cache.cached_fetch(_CACHE_KEY, _TTL, _fetch_price)


class RunPodAdapter:
    name = "runpod"

    def __init__(self, regions_map: dict[str, dict] | None = None) -> None:
        self.regions = regions_map or regions()

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        if not os.environ.get("RUNPOD_API_KEY"):
            return slots
        try:
            price = await _get_price()
        except Exception as exc:
            log.warning("runpod fetch failed: %s", exc)
            return slots
        if price is None:
            return slots

        for s in slots:
            if s.gpu_spot_price_usd_per_hour is None or price < s.gpu_spot_price_usd_per_hour:
                s.gpu_spot_price_usd_per_hour = price
                s.gpu_provider = "runpod"
                s.gpu_model = GPU_DISPLAY
        return slots
