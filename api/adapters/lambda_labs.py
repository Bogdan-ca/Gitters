"""Lambda Labs instance-types pricing adapter.

API: ``GET https://cloud.lambdalabs.com/api/v1/instance-types``. Authentication
is HTTP Basic — username = the API key value, password empty
(``httpx.AsyncClient(auth=(token, ""))``).

We pick the ``gpu_1x_a10`` instance type by default: it is the closest
free-tier-priced single-GPU SKU on Lambda's catalogue and gives a useful
floor price for the cheapest-of-three GPU comparison. If A10 is not present
in the response we fall back to ``gpu_1x_a100_pcie``. The chosen instance's
``price_cents_per_hour`` is divided by 100 to yield USD/hour.

Lambda Labs has no EU region in their public ``instance-types`` listing — the
price is uniform globally — so we broadcast the same price across every slot
regardless of region. This is a known limitation, documented here.

Auth env var: ``LAMBDA_LABS_API_KEY``. If unset, silent-skip.

Fields populated on each ``CandidateSlot``:
  - ``gpu_spot_price_usd_per_hour``
  - ``gpu_provider`` set to ``"lambda_labs"``
  - ``gpu_model`` set to ``"A10"`` (or ``"A100"`` if we fell back)

We only write these when the slot's existing ``gpu_spot_price_usd_per_hour``
is ``None`` or when our price is strictly lower (cheapest-of-three wins).

Failure mode: ``hydrate()`` never raises.
"""
from __future__ import annotations

import logging
import os
from typing import Any

import httpx

from api.adapters import cache
from api.adapters.base import regions
from api.contracts import CandidateSlot

log = logging.getLogger("greenshift.adapter.lambda_labs")

LAMBDA_BASE = "https://cloud.lambdalabs.com/api/v1/instance-types"
PRIMARY_INSTANCE = "gpu_1x_a10"
PRIMARY_MODEL = "A10"
FALLBACK_INSTANCE = "gpu_1x_a100_pcie"
FALLBACK_MODEL = "A100"
_TTL = 86400
_CACHE_KEY = "lambda_labs:instance_types"


async def _fetch_pricing() -> dict[str, Any] | None:
    api_key = os.environ.get("LAMBDA_LABS_API_KEY")
    if not api_key:
        return None
    async with httpx.AsyncClient(timeout=30, auth=(api_key, "")) as c:
        r = await c.get(LAMBDA_BASE)
    r.raise_for_status()
    payload: dict[str, Any] = r.json()
    data: dict[str, Any] = (payload or {}).get("data") or {}

    def _extract(name: str, model: str) -> dict[str, Any] | None:
        entry = data.get(name)
        if not entry:
            return None
        itype = entry.get("instance_type") or {}
        cents = itype.get("price_cents_per_hour")
        if cents is None:
            return None
        try:
            usd = float(cents) / 100.0
        except (TypeError, ValueError):
            return None
        return {"price": usd, "model": model}

    chosen = _extract(PRIMARY_INSTANCE, PRIMARY_MODEL)
    if chosen is None:
        chosen = _extract(FALLBACK_INSTANCE, FALLBACK_MODEL)
    return chosen


async def _get_pricing() -> dict[str, Any] | None:
    return await cache.cached_fetch(_CACHE_KEY, _TTL, _fetch_pricing)


class LambdaLabsAdapter:
    name = "lambda_labs"

    def __init__(self, regions_map: dict[str, dict] | None = None) -> None:
        self.regions = regions_map or regions()

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        if not os.environ.get("LAMBDA_LABS_API_KEY"):
            return slots
        try:
            chosen = await _get_pricing()
        except Exception as exc:
            log.warning("lambda_labs fetch failed: %s", exc)
            return slots
        if not chosen:
            return slots
        price = chosen.get("price")
        model = chosen.get("model") or PRIMARY_MODEL
        if price is None:
            return slots

        for s in slots:
            if s.gpu_spot_price_usd_per_hour is None or price < s.gpu_spot_price_usd_per_hour:
                s.gpu_spot_price_usd_per_hour = price
                s.gpu_provider = "lambda_labs"
                s.gpu_model = model
        return slots
