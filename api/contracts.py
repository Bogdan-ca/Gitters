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
    mode: Literal["naive", "honest", "curtailment_only", "negative_price"] = "honest"


class CarbonComponents(BaseModel):
    execution_carbon_g: float
    transfer_carbon_g: float
    coldstart_carbon_g: float
    total_carbon_g: float


class RejectedAlternative(BaseModel):
    option: str
    carbon_g: float
    reason: str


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


class BudgetStatus(BaseModel):
    team: str
    allocated_g: float
    consumed_g: float
    remaining_g: float
    projected_overrun_pct: float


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
