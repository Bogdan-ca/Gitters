"""Data-source adapters (integration spec §3).

``all_adapters()`` returns a freshly-instantiated list of every adapter in
priority order. The orchestrator and the pre-warm script consume the same
list so the demo and production paths exercise the same hydration sequence.

Order rationale:
  1. Carbon intensity sources first — ElectricityMaps (most EU zones) then
     UK Carbon Intensity (only mutates GB), so GB ends up with NESO data
     and other zones keep ElectricityMaps.
  2. Price sources next — Energy-Charts (no-auth EU), ENTSO-E (override
     when ENTSOE_TOKEN is set), Elexon BMRS (only mutates GB).
  3. Generation mix — ENTSO-E generation, SMARD subregion (only DE).
  4. Static context — Climate TRACE.
  5. Cloud pricing — AWS Spot (boto3) → AWS Pricing Bulk (anonymous
     fills only when boto3 didn't) → Azure Retail → GCP → Hetzner.
  6. GPU pricing — Vast.ai → RunPod → Lambda Labs (cheapest wins).
  7. Weather — Open-Meteo first as primary, then Visual Crossing /
     OpenWeatherMap / Tomorrow.io fill in fields the primary missed.
  8. EIA last as a no-op for forward-compat with a future US zone.

Every adapter silent-skips on missing creds / failed HTTP. The optimizer
treats default field values as "signal unavailable", so the pipeline still
returns a decision when any subset of adapters fails.
"""
from __future__ import annotations

from api.adapters.aws_pricing_bulk import AWSPricingBulkAdapter
from api.adapters.aws_spot import AWSSpotAdapter
from api.adapters.azure_retail import AzureRetailAdapter
from api.adapters.base import Adapter, regions
from api.adapters.carbon import ElectricityMapsAdapter
from api.adapters.climate_trace import ClimateTRACEAdapter
from api.adapters.eia import EIAAdapter
from api.adapters.elexon_bmrs import ElexonBMRSAdapter
from api.adapters.energy_charts import EnergyChartsAdapter
from api.adapters.entsoe_generation import ENTSOEGenerationAdapter
from api.adapters.entsoe_prices import ENTSOEPricesAdapter
from api.adapters.gcp_pricing import GCPPricingAdapter
from api.adapters.hetzner import HetznerAdapter
from api.adapters.lambda_labs import LambdaLabsAdapter
from api.adapters.openweathermap import OpenWeatherMapAdapter
from api.adapters.runpod import RunPodAdapter
from api.adapters.smard import SMARDAdapter
from api.adapters.tomorrowio import TomorrowIOAdapter
from api.adapters.uk_carbon_intensity import UKCarbonIntensityAdapter
from api.adapters.vast_ai import VastAIAdapter
from api.adapters.visual_crossing import VisualCrossingAdapter
from api.adapters.weather import OpenMeteoAdapter


def all_adapters() -> list[Adapter]:
    return [
        # Carbon intensity
        ElectricityMapsAdapter(),
        UKCarbonIntensityAdapter(),
        # Wholesale prices
        EnergyChartsAdapter(),
        ENTSOEPricesAdapter(),
        ElexonBMRSAdapter(),
        # Generation mix
        ENTSOEGenerationAdapter(),
        SMARDAdapter(),
        # Static context
        ClimateTRACEAdapter(),
        # Cloud pricing
        AWSSpotAdapter(),
        AWSPricingBulkAdapter(),
        AzureRetailAdapter(),
        GCPPricingAdapter(),
        HetznerAdapter(),
        # GPU pricing — cheapest wins via in-place comparison.
        VastAIAdapter(),
        RunPodAdapter(),
        LambdaLabsAdapter(),
        # Weather — primary then backups
        OpenMeteoAdapter(),
        VisualCrossingAdapter(),
        OpenWeatherMapAdapter(),
        TomorrowIOAdapter(),
        # US grid context — no-op until a US region is added.
        EIAAdapter(),
    ]


__all__ = ["Adapter", "all_adapters", "regions"]
