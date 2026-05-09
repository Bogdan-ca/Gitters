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
  3. Generation mix — ENTSO-E generation, SMARD subregion (only DE),
     REE (ES), RTE (FR).
  4. US grid sources — EIA v2 (all US BAs in regions.json), CAISO (CA only,
     no-auth backstop). Statnett (Norway, no-auth backstop) for NO2.
  5. Static context — Climate TRACE.
  6. Cloud pricing — AWS Spot (boto3) → AWS Pricing Bulk (anonymous
     fills only when boto3 didn't) → Azure Retail → GCP → Hetzner.
  7. GPU pricing — Vast.ai → RunPod → Lambda Labs (cheapest wins).
  8. Weather — Open-Meteo first as primary, then Visual Crossing /
     OpenWeatherMap / Tomorrow.io fill in fields the primary missed.

Every adapter silent-skips on missing creds / failed HTTP. The optimizer
treats default field values as "signal unavailable", so the pipeline still
returns a decision when any subset of adapters fails.
"""
from __future__ import annotations

from api.adapters.aws_pricing_bulk import AWSPricingBulkAdapter
from api.adapters.aws_spot import AWSSpotAdapter
from api.adapters.azure_retail import AzureRetailAdapter
from api.adapters.base import Adapter, regions
from api.adapters.boavizta import BoaviztaAdapter
from api.adapters.caiso import CAISOAdapter
from api.adapters.carbon import ElectricityMapsAdapter
from api.adapters.climate_trace import ClimateTRACEAdapter
from api.adapters.cso_ireland_dcm01 import CSOIrelandDCM01Adapter
from api.adapters.eia import EIAAdapter
from api.adapters.ejscreen import EJScreenAdapter
from api.adapters.elexon_bmrs import ElexonBMRSAdapter
from api.adapters.elia import EliaAdapter
from api.adapters.ember import EmberClimateAdapter
from api.adapters.energinet import EnerginetAdapter
from api.adapters.energy_charts import EnergyChartsAdapter
from api.adapters.entsoe_generation import ENTSOEGenerationAdapter
from api.adapters.entsoe_prices import ENTSOEPricesAdapter
from api.adapters.epa_egrid import EPAeGRIDAdapter
from api.adapters.ercot import ERCOTAdapter
from api.adapters.eurostat_ewaste import EurostatEwasteAdapter
from api.adapters.gcp_pricing import GCPPricingAdapter
from api.adapters.ghg_protocol import GHGProtocolFactorsAdapter
from api.adapters.hetzner import HetznerAdapter
from api.adapters.jrc_edo import JRCEDOAdapter
from api.adapters.lambda_labs import LambdaLabsAdapter
from api.adapters.nasa_power import NASAPowerAdapter
from api.adapters.openaq import OpenAQAdapter
from api.adapters.operator_badges import OperatorBadgesAdapter
from api.adapters.openweathermap import OpenWeatherMapAdapter
from api.adapters.ree_spain import REEAdapter
from api.adapters.rte_france import RTEFranceAdapter
from api.adapters.runpod import RunPodAdapter
from api.adapters.smard import SMARDAdapter
from api.adapters.statnett import StatnettAdapter
from api.adapters.tomorrowio import TomorrowIOAdapter
from api.adapters.uk_carbon_intensity import UKCarbonIntensityAdapter
from api.adapters.un_ewaste import UNGlobalEwasteMonitorAdapter
from api.adapters.usgs_nwis import USGSNWISAdapter
from api.adapters.us_drought_monitor import USDroughtMonitorAdapter
from api.adapters.vast_ai import VastAIAdapter
from api.adapters.visual_crossing import VisualCrossingAdapter
from api.adapters.weather import OpenMeteoAdapter
from api.adapters.world_bank import WorldBankAdapter
from api.adapters.wri_aqueduct import WRIAqueductAdapter


def all_adapters() -> list[Adapter]:
    return [
        # Carbon intensity — gov sources run AFTER ElectricityMaps so they
        # override the free-tier single-zone constraint with real data.
        ElectricityMapsAdapter(),
        UKCarbonIntensityAdapter(),       # NESO (UK gov), GB only
        EnerginetAdapter(),               # Danish TSO, DK1
        # Wholesale prices
        EnergyChartsAdapter(),
        ENTSOEPricesAdapter(),
        ElexonBMRSAdapter(),              # GB, settled-only
        # Generation mix — gov TSO sources run AFTER ENTSO-E so they override
        # the free-tier ENTSO-E gap.
        ENTSOEGenerationAdapter(),
        SMARDAdapter(),                   # Bundesnetzagentur, DE TSO subregions
        REEAdapter(),                     # Red Eléctrica de España, ES
        RTEFranceAdapter(),               # RTE éCO2mix via ODRE, FR
        # US grid — EIA covers all 5 US BAs when EIA_API_KEY is set.
        # CAISO is a no-auth backstop for California only.
        EIAAdapter(),
        CAISOAdapter(),
        ERCOTAdapter(),                   # 5-min Texas fuel mix, overrides EIA hourly
        # Belgium — Elia open-data backstop for BE.
        EliaAdapter(),
        # Norway — no-auth backstop for NO2.
        StatnettAdapter(),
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
        # Weather — Open-Meteo primary, commercial-tier backups, then NASA
        # POWER (climatological median) as the final tail-fallback.
        OpenMeteoAdapter(),
        VisualCrossingAdapter(),
        OpenWeatherMapAdapter(),
        TomorrowIOAdapter(),
        NASAPowerAdapter(),
        # ----- Sustainability layer -----------------------------------------
        # Country-level fallback: World Bank renewable share + Ember CI.
        WorldBankAdapter(),
        EmberClimateAdapter(),
        # Annual grid emission factors: EPA eGRID (US subregions) then GHG
        # Protocol fallback (non-US, only fills if eGRID didn't).
        EPAeGRIDAdapter(),
        GHGProtocolFactorsAdapter(),
        # Water context: WRI Aqueduct stress + drought (US + EU) + USGS flow.
        WRIAqueductAdapter(),
        USDroughtMonitorAdapter(),
        JRCEDOAdapter(),
        USGSNWISAdapter(),
        # Air quality + community impact.
        OpenAQAdapter(),
        EJScreenAdapter(),
        # E-waste / circularity (Eurostat for EU, UN GEM for US fallback).
        EurostatEwasteAdapter(),
        UNGlobalEwasteMonitorAdapter(),
        # Embodied carbon reference (Boavizta — region-independent).
        BoaviztaAdapter(),
        # Operator + regulatory badges (static lookup).
        OperatorBadgesAdapter(),
        # Ireland DC-load context surfaced on GB region.
        CSOIrelandDCM01Adapter(),
    ]


__all__ = ["Adapter", "all_adapters", "regions"]
