"""GCP Cloud Billing Catalog adapter (spec §4.4 cross-cloud triangulation).

Pulls the public Cloud Billing Catalog SKUs for Compute Engine and extracts
the per-region n1-standard core price. We use n1-standard-2 as a rough
peer of m5.large / Standard_D2s_v3 for cross-cloud price comparison —
2 vCPU, 7.5 GB RAM, on-demand Linux pricing.

Auth: requires a free Google Cloud Console API key in ``GCP_API_KEY``.
If the env var is unset the adapter silent-skips and leaves
``gcp_price_usd_per_hour=None`` on every slot.

The catalog API returns prices via ``pricingExpression.tieredRates[].unitPrice``
as ``{units: str, nanos: int}``. Compute Engine SKUs are priced per
*core-hour* / *GB-hour* in USD, with ``usageUnit: "h"``. We sum core +
RAM components for a rough hourly figure for a 2 vCPU / 7.5 GB machine.
"""
from __future__ import annotations

import logging
import os
from typing import Any

import httpx

from api.adapters import cache
from api.adapters.base import regions
from api.contracts import CandidateSlot

log = logging.getLogger("greenshift.adapter.gcp_pricing")

# Compute Engine service ID — well-known constant published by Google.
_COMPUTE_ENGINE_SERVICE_ID = "6F81-5844-456A"
_GCP_BASE = "https://cloudbilling.googleapis.com/v1/services/{svc}/skus"
_TTL = 86400  # 24h

# n1-standard-2 == 2 vCPU, 7.5 GB RAM. Closest stable peer to m5.large.
_TARGET_CORES = 2
_TARGET_RAM_GB = 7.5

# regions.json doesn't carry a gcp_region field; map AWS region → GCP region.
_AWS_TO_GCP_REGION: dict[str, str] = {
    "eu-central-1": "europe-west3",       # Frankfurt
    "eu-north-1":   "europe-north1",      # Finland
    "eu-south-2":   "europe-southwest1",  # Madrid
    "eu-west-3":    "europe-west9",       # Paris
    "eu-west-2":    "europe-west2",       # London
}


def _unit_price_usd(unit_price: dict[str, Any]) -> float:
    """Convert {units, nanos} → float USD."""
    try:
        units = float(unit_price.get("units", 0) or 0)
    except (TypeError, ValueError):
        units = 0.0
    nanos = unit_price.get("nanos", 0) or 0
    try:
        nanos_f = float(nanos)
    except (TypeError, ValueError):
        nanos_f = 0.0
    return units + nanos_f * 1e-9


async def _fetch_all_skus(api_key: str) -> list[dict[str, Any]]:
    """Page through Compute Engine SKUs."""
    url = _GCP_BASE.format(svc=_COMPUTE_ENGINE_SERVICE_ID)
    out: list[dict[str, Any]] = []
    params: dict[str, str] = {"key": api_key, "pageSize": "5000"}
    async with httpx.AsyncClient(timeout=30) as c:
        while True:
            r = await c.get(url, params=params)
            r.raise_for_status()
            payload = r.json() or {}
            out.extend(payload.get("skus", []) or [])
            token = payload.get("nextPageToken")
            if not token:
                break
            params = {"key": api_key, "pageSize": "5000", "pageToken": token}
    return out


def _hourly_price_for_region(skus: list[dict[str, Any]], gcp_region: str) -> float | None:
    """Find n1-standard core + RAM SKUs in this region, return hourly USD."""
    core_price: float | None = None
    ram_price: float | None = None

    for sku in skus:
        if not isinstance(sku, dict):
            continue
        cat = sku.get("category", {}) or {}
        if cat.get("resourceFamily") != "Compute":
            continue
        if cat.get("usageType") not in ("OnDemand",):
            continue
        regions_list = sku.get("serviceRegions", []) or []
        if gcp_region not in regions_list:
            continue
        desc = (sku.get("description") or "").lower()
        # Filter out preemptible / sole-tenant / custom / commitment.
        if "preemptible" in desc or "spot" in desc:
            continue
        if "commitment" in desc:
            continue
        if "sole tenancy" in desc or "sole-tenant" in desc:
            continue
        if "custom" in desc:
            continue
        if "n1" not in desc:
            continue
        if "predefined instance core" not in desc and "predefined instance ram" not in desc:
            continue

        rates = ((sku.get("pricingInfo") or [{}])[0]
                 .get("pricingExpression", {})
                 .get("tieredRates", []) or [])
        if not rates:
            continue
        unit_price = rates[0].get("unitPrice", {}) or {}
        price = _unit_price_usd(unit_price)
        if price <= 0:
            continue

        usage_unit = (
            (sku.get("pricingInfo") or [{}])[0]
            .get("pricingExpression", {})
            .get("usageUnit", "")
        )
        # Compute SKUs publish "h" for per-hour or "s" for per-second; convert.
        if usage_unit == "s":
            price = price * 3600.0

        if "predefined instance core" in desc:
            if core_price is None or price < core_price:
                core_price = price
        elif "predefined instance ram" in desc:
            if ram_price is None or price < ram_price:
                ram_price = price

    if core_price is None or ram_price is None:
        return None
    return core_price * _TARGET_CORES + ram_price * _TARGET_RAM_GB


async def _get_price(api_key: str, gcp_region: str) -> float | None:
    async def fetcher() -> float | None:
        skus = await _fetch_all_skus(api_key)
        return _hourly_price_for_region(skus, gcp_region)

    return await cache.cached_fetch(
        f"gcp:n1std2:{gcp_region}",
        _TTL,
        fetcher,
    )


class GCPPricingAdapter:
    name = "gcp_pricing"

    def __init__(self, regions_map: dict[str, dict] | None = None) -> None:
        self.regions = regions_map or regions()

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        api_key = os.getenv("GCP_API_KEY")
        if not api_key:
            log.info("gcp_pricing: GCP_API_KEY not set — skipping")
            return slots

        gcp_regions: set[str] = set()
        for s in slots:
            cfg = self.regions.get(s.region)
            if not cfg:
                continue
            aws_r = cfg.get("aws_region")
            gcp_r = _AWS_TO_GCP_REGION.get(aws_r) if aws_r else None
            if gcp_r:
                gcp_regions.add(gcp_r)

        prices: dict[str, float | None] = {}
        for gcp_r in gcp_regions:
            try:
                prices[gcp_r] = await _get_price(api_key, gcp_r)
            except Exception as exc:
                log.warning("gcp_pricing fetch failed for %s: %s", gcp_r, exc)
                prices[gcp_r] = None

        for s in slots:
            try:
                cfg = self.regions.get(s.region)
                if not cfg:
                    continue
                aws_r = cfg.get("aws_region")
                gcp_r = _AWS_TO_GCP_REGION.get(aws_r) if aws_r else None
                if not gcp_r:
                    continue
                price = prices.get(gcp_r)
                if price is None:
                    continue
                s.gcp_price_usd_per_hour = price
            except Exception as exc:
                log.warning("gcp_pricing hydrate error for %s: %s", s.region, exc)
                continue
        return slots
