"""Pre-warm the cache before the demo (integration spec §5).

Builds a 5-region × 48-hour candidate grid and runs every adapter against it.
SQLite cache absorbs the writes; the live demo path then reads from cache
only. Run on demo morning, then again ~30 min before the pitch.

Adapters that lack credentials log and silently skip — see the per-adapter
docstrings for fallback behavior.
"""
from __future__ import annotations

import asyncio
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from api.adapters import all_adapters, regions
from api.contracts import CandidateSlot

HOURS_AHEAD = 48


def candidate_grid(hours_ahead: int = HOURS_AHEAD) -> list[CandidateSlot]:
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    region_codes = list(regions().keys())
    return [
        CandidateSlot(region=code, start_time=now + timedelta(hours=h))
        for code in region_codes
        for h in range(hours_ahead)
    ]


def _populated(adapter_name: str, slots: list[CandidateSlot]) -> int:
    """Count how many slots got real data from a given adapter."""
    if adapter_name == "electricitymaps":
        return sum(1 for s in slots if s.intensity_source == "electricitymaps")
    if adapter_name == "uk_carbon_intensity":
        return sum(1 for s in slots if s.intensity_source == "uk_carbon_intensity")
    if adapter_name == "energinet":
        return sum(1 for s in slots if s.intensity_source == "energinet")
    if adapter_name == "rte_eco2mix":
        return sum(1 for s in slots if s.intensity_source == "rte_eco2mix")
    if adapter_name == "ree_spain":
        # REE writes only generation MW, not intensity — use total_generation_mw.
        return sum(1 for s in slots if s.region == "ES" and s.total_generation_mw > 0)
    if adapter_name in ("energy_charts", "entsoe_prices"):
        return sum(1 for s in slots if s.day_ahead_price_eur_per_mwh != 0.0 or s.is_negative_price)
    if adapter_name == "elexon_bmrs":
        return sum(1 for s in slots if s.system_price_eur_per_mwh is not None)
    if adapter_name == "entsoe_generation":
        return sum(1 for s in slots if s.total_generation_mw > 0)
    if adapter_name == "smard":
        return sum(1 for s in slots if s.subregion_intensity)
    if adapter_name == "climate_trace":
        return sum(1 for s in slots if s.regional_emissions_inventory_mt is not None)
    if adapter_name in ("aws_spot", "aws_pricing_bulk", "azure_retail"):
        return sum(1 for s in slots if s.spot_price_usd_per_hour is not None)
    if adapter_name == "gcp_pricing":
        return sum(1 for s in slots if s.gcp_price_usd_per_hour is not None)
    if adapter_name == "hetzner":
        return sum(1 for s in slots if s.hetzner_price_eur_per_hour is not None)
    if adapter_name in ("vast_ai", "runpod", "lambda_labs"):
        return sum(1 for s in slots if s.gpu_provider == adapter_name)
    if adapter_name == "open_meteo":
        return sum(1 for s in slots if s.wind_speed_ms is not None or s.cloud_cover_pct is not None)
    if adapter_name in ("visual_crossing", "openweathermap", "tomorrow_io", "nasa_power"):
        return sum(1 for s in slots if s.weather_source == adapter_name)
    if adapter_name == "eia":
        return sum(1 for s in slots if s.intensity_source == "eia")
    if adapter_name == "caiso":
        return sum(1 for s in slots if s.intensity_source == "caiso")
    if adapter_name == "statnett":
        return sum(1 for s in slots if s.intensity_source == "statnett")
    return 0


async def main() -> None:
    slots = candidate_grid()
    print(f"prewarm: {len(slots)} slots across {len(regions())} regions, {HOURS_AHEAD}h horizon")
    for adapter in all_adapters():
        try:
            slots = await adapter.hydrate(slots)
            n = _populated(adapter.name, slots)
            print(f"  {adapter.name:>22}: ok ({n}/{len(slots)} populated)")
        except Exception as exc:
            print(f"  {adapter.name:>22}: FAILED — {exc}")

    # Quick summary so the operator knows what landed.
    neg = sum(1 for s in slots if s.is_negative_price)
    low = sum(1 for s in slots if s.is_low_price)
    fallback = sum(1 for s in slots if s.intensity_source == "fallback")
    print(
        f"summary: {neg} negative-price slots, {low} low-price slots, "
        f"{fallback} carbon-fallback slots in the next {HOURS_AHEAD}h"
    )


if __name__ == "__main__":
    asyncio.run(main())
