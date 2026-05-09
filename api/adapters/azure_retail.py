"""Azure Retail Prices adapter (spec §4.5).

Public Azure pricing endpoint, no auth required. Used as the no-credentials
alternative (or supplement) to AWS Spot. Populates the spot fields only when
the AWS adapter has not already populated them, so AWS wins when both are
configured.

Notes from live API:
- The retail API returns ``priceType: null`` for many spot entries, so we do
  not filter on that field — we filter on ``contains(meterName, 'Spot')``
  and the SKU directly. The ``$filter`` value the spec proposes also
  excludes valid entries because of this.
- Multiple rows per SKU are common (one per OS / region availability set).
  We pick the minimum unit price as the headline number per the spec.
"""
from __future__ import annotations

import logging
from typing import Any

import httpx

from api.adapters import cache
from api.adapters.base import regions
from api.contracts import CandidateSlot

log = logging.getLogger("greenshift.adapter.azure_retail")

AZURE_BASE = "https://prices.azure.com/api/retail/prices"
INSTANCE_SKU = "Standard_D2s_v3"  # cross-cloud peer of m5.large
_TTL = 3600


async def _fetch(azure_region: str) -> float | None:
    params = {
        "$filter": (
            "serviceName eq 'Virtual Machines' and "
            f"armRegionName eq '{azure_region}' and "
            f"armSkuName eq '{INSTANCE_SKU}' and "
            "contains(meterName, 'Spot')"
        )
    }
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.get(AZURE_BASE, params=params)
    r.raise_for_status()
    payload = r.json()
    items: list[dict[str, Any]] = payload.get("Items", []) or []
    prices = [float(it["unitPrice"]) for it in items if it.get("unitPrice") is not None]
    if not prices:
        return None
    return min(prices)


async def _get_price(azure_region: str) -> float | None:
    return await cache.cached_fetch(
        f"azureretail:{azure_region}:{INSTANCE_SKU}",
        _TTL,
        lambda: _fetch(azure_region),
    )


class AzureRetailAdapter:
    name = "azure_retail"

    def __init__(self, regions_map: dict[str, dict] | None = None) -> None:
        self.regions = regions_map or regions()

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        azure_regions = {
            self.regions[s.region]["azure_region"]
            for s in slots
            if s.region in self.regions and self.regions[s.region].get("azure_region")
        }
        prices: dict[str, float | None] = {}
        for ar in azure_regions:
            try:
                prices[ar] = await _get_price(ar)
            except Exception as exc:
                log.warning("azure_retail fetch failed for %s: %s", ar, exc)
                prices[ar] = None

        for s in slots:
            cfg = self.regions.get(s.region)
            if not cfg:
                continue
            ar = cfg.get("azure_region")
            if not ar:
                continue
            price = prices.get(ar)
            if price is None:
                continue
            # Don't overwrite AWS — AWS spot has cleaner historical data
            # so we let it win when present.
            if s.spot_price_usd_per_hour is None:
                s.spot_price_usd_per_hour = price
                # No multi-region baseline for Azure spot; leave neutral signal.
                s.spot_capacity_signal = 1.0
        return slots
