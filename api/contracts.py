"""Frozen contracts at the boundary.

These models are agreed at hour 1 and don't change. Every component reads or
writes these shapes; nothing else crosses module boundaries.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


# --- API-level models (cross HTTP boundary) ---------------------------------

class Compute(BaseModel):
    cpu: int
    memory_gb: int
    gpu: str | None = None


class JobManifest(BaseModel):
    job_id: str
    deadline: datetime
    compute: Compute
    estimated_kwh: float
    data_size_gb: float = 0
    source_region: str
    allowed_regions: list[str]
    priority: Literal["low", "medium", "high"] = "medium"
    team: str
    mode: Literal[
        "naive",
        "honest",
        "curtailment_only",
        "negative_price",
        "baseline",
    ] = "honest"
    # Only consulted when mode == "baseline". Picks which carbon-blind LB
    # heuristic the strawman scheduler runs. Default mirrors the dominant
    # real-world pattern: pin compute to the data's home region.
    scheduler_strategy: Literal[
        "source_pin", "round_robin", "least_loaded", "random"
    ] = "source_pin"


class CarbonComponents(BaseModel):
    execution_carbon_g: float
    transfer_carbon_g: float
    coldstart_carbon_g: float
    total_carbon_g: float


class RejectedAlternative(BaseModel):
    option: str
    carbon_g: float
    reason: str


class PipelineStage(BaseModel):
    """One row in the per-decision pipeline overhead trace."""

    label: str
    detail: str
    duration_ms: float
    energy_wh: float
    co2_g: float


class DecisionOverhead(BaseModel):
    """Cost ledger for the *act of deciding* (not the workload itself).

    Lets the dashboard contrast "savings delivered" against "overhead burned
    to compute the savings." A real LB has overhead too — see ``mode``.
    """

    mode: str
    host_intensity_g_per_kwh: float
    stages: list[PipelineStage]
    total_duration_ms: float
    total_energy_wh: float
    total_co2_g: float


class Decision(BaseModel):
    job_id: str
    region: str | None  # null on refusal
    start_time: datetime | None
    components: CarbonComponents
    naive_estimate_g: float
    honest_savings_g: float
    curtailment_active: bool
    budget_remaining_g: float
    explanation: str
    rejected_alternatives: list[RejectedAlternative] = Field(default_factory=list)
    # Optional overhead trace. None on refusals where the orchestrator
    # short-circuited before the full pipeline ran.
    overhead: DecisionOverhead | None = None
    # Job's origin region — preserved so the dashboard can draw a
    # source→placement arc per scheduler. Optional for backward compat
    # with audit rows written before this field existed.
    source_region: str | None = None


class BudgetStatus(BaseModel):
    team: str
    allocated_g: float
    consumed_g: float
    remaining_g: float
    projected_overrun_pct: float


class LiveRegionState(BaseModel):
    """Current-hour energy state for one region.

    Populated by hydrating a single ``CandidateSlot`` (region, now-floor-hour)
    through every adapter. Used by ``GET /live`` to render a live energy map
    of Europe — one tile per region with carbon, price, mix, and weather.
    Map renderers consume ``lat`` / ``lng`` / ``display_name`` directly.
    """

    region: str
    display_name: str
    lat: float
    lng: float
    as_of: datetime  # the slot's start_time (current floor-hour, UTC)

    # Carbon
    intensity_g_per_kwh: float
    intensity_source: str
    fossil_pct: float
    intensity_index: str | None = None  # GB only — categorical
    stale: bool = False

    # Wholesale price
    day_ahead_price_eur_per_mwh: float = 0.0
    is_negative_price: bool = False
    is_low_price: bool = False
    system_price_eur_per_mwh: float | None = None  # GB only

    # Generation mix (MW)
    wind_mw: float = 0.0
    solar_mw: float = 0.0
    nuclear_mw: float = 0.0
    fossil_mw: float = 0.0
    total_generation_mw: float = 0.0
    renewable_share_pct: float = 0.0  # derived, for the map's color ramp

    # Weather
    wind_speed_ms: float | None = None
    cloud_cover_pct: float | None = None
    solar_ghi_w_m2: float | None = None
    weather_narrative: str = ""
    weather_source: str = ""

    # Cloud / GPU pricing
    spot_price_usd_per_hour: float | None = None
    gpu_spot_price_usd_per_hour: float | None = None
    gpu_provider: str = ""
    gpu_model: str = ""
    hetzner_price_eur_per_hour: float | None = None
    gcp_price_usd_per_hour: float | None = None

    # SMARD subregion intensity (DE only, empty dict otherwise)
    subregion_intensity: dict[str, float] = Field(default_factory=dict)


class LiveSnapshot(BaseModel):
    """Bundle returned by ``GET /live`` — every region in one payload."""

    fetched_at: datetime
    regions: list[LiveRegionState]


class SustainabilityRegionState(BaseModel):
    """Per-region sustainability projection for ``GET /sustainability``.

    Aggregates every sustainability-relevant signal — grid carbon, country
    renewable share, water stress, drought, air quality, community impact,
    e-waste recycling rate, embodied carbon reference, and operator/regulatory
    badges — pulled from ~15 government, agency, NGO, and operator data
    sources. Field-level provenance is encoded in the ``*_source`` strings;
    `attributions` lists every upstream cited per CC-BY / OGL / Etalab /
    Copernicus / IEA terms.
    """

    region: str
    display_name: str
    lat: float
    lng: float
    as_of: datetime

    # Carbon / electricity
    grid_intensity_g_per_kwh: float
    grid_intensity_source: str
    grid_intensity_annual_g_per_kwh: float | None = None
    grid_intensity_annual_source: str = ""
    fossil_pct: float = 0.0
    renewable_share_pct: float = 0.0
    country_renewable_share_pct: float | None = None
    country_grid_intensity_g_per_kwh: float | None = None
    regional_emissions_inventory_mt: float | None = None

    # Water
    water_stress_score: float | None = None
    water_stress_label: str = ""
    drought_status: str = ""
    streamflow_anomaly_pct: float | None = None

    # Air quality
    air_quality_pm25_ug_m3: float | None = None
    air_quality_no2_ug_m3: float | None = None
    air_quality_aqi: int | None = None
    air_quality_source: str = ""

    # Community impact
    community_burden_percentile: float | None = None

    # E-waste / circular economy
    ewaste_recycling_pct: float | None = None
    ewaste_kg_per_capita: float | None = None

    # Embodied carbon reference (per representative server, kg CO2e)
    embodied_kgco2e_reference_server: float | None = None
    embodied_source: str = ""

    # Operator + regulatory metadata (static lookups)
    operator_targets: list[str] = Field(default_factory=list)
    regulatory_disclosures: list[str] = Field(default_factory=list)
    eu_coc_participant: bool = False
    cndcp_signatory: bool = False

    # Source attribution for the response payload
    attributions: list[str] = Field(default_factory=list)


class SustainabilitySnapshot(BaseModel):
    """Bundle returned by ``GET /sustainability``."""

    fetched_at: datetime
    regions: list[SustainabilityRegionState]
    methodology: list[str] = Field(default_factory=list)
    sources: list[str] = Field(default_factory=list)


# --- Internal optimizer types (do NOT cross the API boundary) ---------------

@dataclass
class CandidateSlot:
    """Unified slot shape (integration spec §2).

    Every adapter writes into one or more groups of fields. The optimizer
    consumes this single shape and never knows which adapter produced what.
    Any adapter may fail silently — the slot is still usable, just with
    None / zero / stale=True in some fields.
    """

    # Identity
    region: str
    start_time: datetime

    # Carbon — ElectricityMaps
    intensity_g_per_kwh: float = 0.0
    fossil_pct: float = 0.0
    intensity_source: str = "pending"  # electricitymaps | entsoe_derived | fallback

    # Generation mix — ENTSO-E generation
    wind_mw: float = 0.0
    solar_mw: float = 0.0
    nuclear_mw: float = 0.0
    fossil_mw: float = 0.0
    total_generation_mw: float = 0.0

    # Wholesale price — ENTSO-E day-ahead
    day_ahead_price_eur_per_mwh: float = 0.0
    is_negative_price: bool = False
    is_low_price: bool = False

    # Compute capacity — AWS Spot / Azure Retail
    spot_price_usd_per_hour: float | None = None
    spot_capacity_signal: float = 1.0  # 0..1, lower = more idle capacity

    # Weather — Open-Meteo (primary), Visual Crossing / OpenWeatherMap /
    # Tomorrow.io as backups. ``weather_source`` records which one won.
    wind_speed_ms: float | None = None
    cloud_cover_pct: float | None = None
    solar_ghi_w_m2: float | None = None    # shortwave (global horizontal) irradiance
    solar_dni_w_m2: float | None = None    # direct normal irradiance
    weather_narrative: str = ""
    weather_source: str = ""

    # UK Carbon Intensity (NESO) — only populated when region == "GB"
    gb_intensity_index: str = ""           # very low | low | moderate | high | very high

    # Elexon BMRS Insights — UK system (imbalance) price, only for GB
    system_price_eur_per_mwh: float | None = None

    # SMARD.de — German subregion intensity for the four TSO control zones.
    # Keyed by zone label ("50Hertz", "Amprion", "TenneT", "TransnetBW").
    # Populated only for region == "DE".
    subregion_intensity: dict[str, float] = field(default_factory=dict)

    # GPU spot pricing — Vast.ai / RunPod / Lambda Labs. The cheapest of
    # the three wins and `gpu_provider` records who.
    gpu_spot_price_usd_per_hour: float | None = None
    gpu_provider: str = ""
    gpu_model: str = ""

    # Hetzner / GCP cross-cloud pricing triangulation.
    hetzner_price_eur_per_hour: float | None = None
    gcp_price_usd_per_hour: float | None = None

    # Climate TRACE static inventory context (regional, not slot-time).
    regional_emissions_inventory_mt: float | None = None

    # --- Sustainability fields (populated by /sustainability adapters) ---
    # Water context (WRI Aqueduct, JRC EDO, USGS, US Drought Monitor)
    water_stress_score: float | None = None        # WRI Aqueduct BWS, 0-5
    water_stress_label: str = ""                   # low | low-medium | medium-high | high | extremely high
    drought_status: str = ""                       # "" | D0..D4 (US) | watch | warning | alert (EU CDI)
    streamflow_anomaly_pct: float | None = None    # USGS NWIS percentile vs historical

    # Air quality (OpenAQ + EEA)
    air_quality_pm25_ug_m3: float | None = None
    air_quality_no2_ug_m3: float | None = None
    air_quality_aqi: int | None = None
    air_quality_source: str = ""

    # Community impact (US EPA EJScreen)
    community_burden_percentile: float | None = None  # 0-100 EJ index percentile

    # Country-level fallback (World Bank, Ember Climate)
    country_renewable_share_pct: float | None = None        # WB EG.ELC.RNEW.ZS
    country_grid_intensity_g_per_kwh: float | None = None   # Ember annual

    # E-waste & circular economy (Eurostat, UN Global E-waste Monitor)
    ewaste_recycling_pct: float | None = None      # collected & recovered share
    ewaste_kg_per_capita: float | None = None

    # Annual grid emission factor (EPA eGRID for US, GHG Protocol fallback elsewhere)
    grid_intensity_annual_g_per_kwh: float | None = None
    grid_intensity_annual_source: str = ""

    # Embodied carbon reference (Boavizta — single representative server)
    embodied_kgco2e_reference_server: float | None = None
    embodied_source: str = ""

    # Operator targets / regulatory disclosures (static lookup)
    operator_targets: list[str] = field(default_factory=list)        # e.g. ["RE100:2030", "SBTi:1.5C"]
    regulatory_disclosures: list[str] = field(default_factory=list)  # e.g. ["EU 2024/1364", "EnEfG"]
    eu_coc_participant: bool = False
    cndcp_signatory: bool = False

    # Provenance
    fetched_at: datetime | None = None
    stale: bool = False

    # Legacy curtailment heuristic — kept for the curtailment_only mode and
    # for older tests. The negative-price signal supersedes it.
    curtailment_mwh: float = 0.0


@dataclass
class CandidateResult:
    slot: CandidateSlot
    execution_g: float
    transfer_g: float
    coldstart_g: float
    total_g: float
    naive_g: float
    curtailment_active: bool
    negative_price_active: bool = False
