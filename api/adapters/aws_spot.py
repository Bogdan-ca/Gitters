"""AWS Spot price-history adapter (spec §4.4).

Spot prices are an indirect proxy for idle capacity in a region: a low spot
price right now means there's slack the optimizer can fill without
displacing anyone, which means scheduling there has no displacement effect.

Documented on the trade-offs slide as a *soft* signal, not a hard correction.

This adapter is optional. If ``boto3`` is not installed OR no AWS credentials
are available, every call silently leaves ``spot_price_usd_per_hour=None``
and ``spot_capacity_signal=1.0`` (no preference) — the optimizer behaves as
though the signal doesn't exist, which is the conservative default.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from api.adapters import cache
from api.adapters.base import regions
from api.contracts import CandidateSlot

log = logging.getLogger("greenshift.adapter.aws_spot")

INSTANCE_TYPE = "m5.large"
_TTL = 900  # 15 minutes

# Hardcoded 7-day median per AWS region in USD/hour. Refine with real data
# during pre-warm if time permits; the absolute number doesn't matter, only
# the ratio against the live spot price (= the capacity_signal).
REFERENCE_PRICE = {
    "eu-central-1": 0.040,
    "eu-north-1":   0.035,
    "eu-south-2":   0.038,
    "eu-west-3":    0.042,
}


def _ec2_client(aws_region: str):
    """Lazy boto3 import — raises so the caller can silent-skip."""
    import boto3  # type: ignore[import-not-found]
    return boto3.client("ec2", region_name=aws_region)


async def _fetch(aws_region: str) -> float | None:
    try:
        ec2 = _ec2_client(aws_region)
        end = datetime.now(timezone.utc)
        start = end - timedelta(hours=1)
        resp = ec2.describe_spot_price_history(
            InstanceTypes=[INSTANCE_TYPE],
            ProductDescriptions=["Linux/UNIX"],
            StartTime=start,
            EndTime=end,
            MaxResults=20,
        )
    except ImportError as exc:
        log.info("aws_spot: boto3 not installed — skipping (%s)", exc)
        return None
    except Exception as exc:
        log.warning("aws_spot fetch failed for %s: %s", aws_region, exc)
        return None

    prices = [float(r["SpotPrice"]) for r in resp.get("SpotPriceHistory", [])]
    if not prices:
        return None
    return sum(prices) / len(prices)


async def _get_price(aws_region: str) -> float | None:
    return await cache.cached_fetch(
        f"awsspot:{aws_region}:{INSTANCE_TYPE}",
        _TTL,
        lambda: _fetch(aws_region),
    )


class AWSSpotAdapter:
    name = "aws_spot"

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
                log.warning("aws_spot _get_price unexpected error for %s: %s", aws_region, exc)
                prices[aws_region] = None

        for s in slots:
            cfg = self.regions.get(s.region)
            if not cfg:
                continue
            aws_r = cfg.get("aws_region")
            if not aws_r:
                continue
            price = prices.get(aws_r)
            if price is None:
                continue
            s.spot_price_usd_per_hour = price
            ref = REFERENCE_PRICE.get(aws_r, 0.04)
            s.spot_capacity_signal = max(0.0, min(1.0, price / ref))
        return slots
