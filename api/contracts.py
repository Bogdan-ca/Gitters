"""Frozen contracts at the boundary.

These models are agreed at hour 1 and don't change. Every component reads or
writes these shapes; nothing else crosses module boundaries.
"""
from __future__ import annotations

from dataclasses import dataclass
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
    mode: Literal["naive", "honest", "curtailment_only"] = "honest"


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
    region: str
    start_time: datetime
    intensity_g_per_kwh: float
    fossil_pct: float
    curtailment_mwh: float


@dataclass
class CandidateResult:
    slot: CandidateSlot
    execution_g: float
    transfer_g: float
    coldstart_g: float
    total_g: float
    naive_g: float
    curtailment_active: bool
