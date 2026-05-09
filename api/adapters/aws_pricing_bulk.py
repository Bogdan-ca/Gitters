"""AWS Bulk Pricing API adapter — anonymous, no IAM (spec §4.4 fallback).

This is the no-credentials replacement for the boto3-driven ``aws_spot``
adapter. AWS publishes the entire EC2 price list as flat JSON under
``https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonEC2/...``
which is anonymous. We fetch the *per-region* file (the global one is ~1 GB
so we never touch it) and pull the on-demand Linux/Shared price for the
same instance type that ``aws_spot.py`` uses (``m5.large``).

Caveats:
- The bulk feed publishes on-demand pricing; live spot prices live in a
  separate stream that is not anonymously accessible. On-demand is fine
  here as a cross-cloud capacity proxy — we only need a stable per-region
  price signal for the optimizer's ranking.
- The boto3-backed ``aws_spot.py`` still wins when AWS credentials are
  configured because it returns *current* spot. This adapter only writes
  to ``spot_price_usd_per_hour`` if the field is still ``None``.
- ``spot_capacity_signal`` is left at the neutral 1.0 — we have no
  multi-region baseline for on-demand prices and don't want to invent one.
"""
from __future__ import annotations

import logging
from typing import Any

import httpx

from api.adapters import cache
from api.adapters.base import regions
from api.contracts import CandidateSlot

log = logging.getLogger("greenshift.adapter.aws_pricing_bulk")

_INSTANCE_TYPE = "m5.large"
_AWS_PRICING_BASE = (
    "https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonEC2/current/"
    "{region}/index.json"
)
_TTL = 86400  # 24h — bulk pricing changes rarely


async def _fetch(aws_region: str) -> float | None:
    url = _AWS_PRICING_BASE.format(region=aws_region)
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.get(url)
    r.raise_for_status()
    payload: dict[str, Any] = r.json()

    products: dict[str, Any] = payload.get("products", {}) or {}
    matching_skus: set[str] = set()
    for sku, prod in products.items():
        if not isinstance(prod, dict):
            continue
        if prod.get("productFamily") != "Compute Instance":
            continue
        attrs = prod.get("attributes", {}) or {}
        if attrs.get("instanceType") != _INSTANCE_TYPE:
            continue
        if attrs.get("operatingSystem") != "Linux":
            continue
        if attrs.get("tenancy") != "Shared":
            continue
        if attrs.get("preInstalledSw") != "NA":
            continue
        matching_skus.add(sku)

    if not matching_skus:
        return None

    on_demand: dict[str, Any] = (payload.get("terms", {}) or {}).get("OnDemand", {}) or {}
    prices: list[float] = []
    for sku in matching_skus:
        sku_terms = on_demand.get(sku, {}) or {}
        for term in sku_terms.values():
            dims = (term or {}).get("priceDimensions", {}) or {}
            for dim in dims.values():
                ppu = ((dim or {}).get("pricePerUnit", {}) or {}).get("USD")
                if ppu is None:
                    continue
                try:
                    val = float(ppu)
                except (TypeError, ValueError):
                    continue
                if val > 0:
                    prices.append(val)

    if not prices:
        return None
    return min(prices)


async def _get_price(aws_region: str) -> float | None:
    return await cache.cached_fetch(
        f"aws_pricing:ec2:{aws_region}:m5large",
        _TTL,
        lambda: _fetch(aws_region),
    )


class AWSPricingBulkAdapter:
    name = "aws_pricing_bulk"

    def __init__(self, regions_map: dict[str, dict] | None = None) -> None:
        self.regions = regions_map or regions()

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        aws_regions = {
            self.regions[s.region]["aws_region"]
            for s in slots
            if s.region in self.regions and self.regions[s.region].get("aws_region")
        }
        prices: dict[str, float | None] = {}
        for aws_region in aws_regions:
            try:
                prices[aws_region] = await _get_price(aws_region)
            except Exception as exc:
                log.warning("aws_pricing_bulk fetch failed for %s: %s", aws_region, exc)
                prices[aws_region] = None

        for s in slots:
            try:
                cfg = self.regions.get(s.region)
                if not cfg:
                    continue
                aws_r = cfg.get("aws_region")
                if not aws_r:
                    continue
                price = prices.get(aws_r)
                if price is None:
                    continue
                # Don't overwrite the boto3 spot adapter — current spot beats
                # static on-demand when both are present.
                if s.spot_price_usd_per_hour is None:
                    s.spot_price_usd_per_hour = price
                    # No baseline for on-demand; leave the neutral signal.
                    s.spot_capacity_signal = 1.0
            except Exception as exc:
                log.warning("aws_pricing_bulk hydrate error for %s: %s", s.region, exc)
                continue
        return slots
