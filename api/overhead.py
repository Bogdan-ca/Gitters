"""Per-decision overhead accounting.

The whole pitch falls flat if we can't show what GreenShift itself burns.
Every decision touches:

  1. Slot enumeration       — pure CPU on the orchestrator
  2. Adapter hydration      — N upstream HTTP calls (most cache-hit)
  3. Optimizer scoring      — pure CPU per slot
  4. Budget check           — one DB read
  5. LLM explanation        — one provider call (~0.3 Wh)
  6. Decision write         — one DB row

Each step gets a documented energy estimate and a g CO2 figure derived
from the data center's grid intensity. Constants are deliberately
conservative — overestimating overhead makes the savings claim more
defensible, not less.

Sources for the constants (mostly back-of-the-envelope, ranges noted):

  - LLM inference: 0.1-1 Wh per chat completion has been reported by
    multiple studies (Patterson 2023; Luccioni et al. 2024; OpenAI
    public statements). 0.3 Wh is a middle estimate for a small/medium
    model; we err high.
  - HTTP API request: roughly 0.5-2 mWh per round-trip when you account
    for server CPU + cross-region network. 1 mWh used here.
  - Optimizer scoring: 50 W TDP × 100 µs/slot = 5 µJ ≈ 1.4 µWh per slot.
    Using 5 µWh to cover Python overhead.
  - DB write: ~3-5 ms on SSD at ~3 W = 4 µWh per row.

The grid intensity of the data center hosting GreenShift defaults to
400 gCO2/kWh (rough global average); override with
GREENSHIFT_HOST_INTENSITY_G_PER_KWH for a region-aware figure.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Literal

# --- per-step energy constants (Wh) ---------------------------------------
# Each "step" is one occurrence: one HTTP call, one slot scored, one row.
LLM_CALL_WH = 0.3
HTTP_REQUEST_WH = 0.001
OPTIMIZER_PER_SLOT_WH = 0.000005
DB_WRITE_WH = 0.000004
DB_READ_WH = 0.000002


def _host_intensity_g_per_kwh() -> float:
    raw = os.getenv("GREENSHIFT_HOST_INTENSITY_G_PER_KWH", "400")
    try:
        return max(0.0, float(raw))
    except ValueError:
        return 400.0


@dataclass
class Stage:
    """One row in the per-decision pipeline trace."""

    label: str
    detail: str
    duration_ms: float
    energy_wh: float
    co2_g: float

    def as_dict(self) -> dict:
        return {
            "label": self.label,
            "detail": self.detail,
            "duration_ms": round(self.duration_ms, 2),
            "energy_wh": round(self.energy_wh, 6),
            "co2_g": round(self.co2_g, 4),
        }


def _g(wh: float, intensity_g_per_kwh: float) -> float:
    return (wh / 1000.0) * intensity_g_per_kwh


def estimate(
    *,
    mode: Literal["baseline", "honest", "naive", "curtailment_only", "negative_price"],
    slots: int,
    adapters: int,
    llm_called: bool,
    timings_ms: dict[str, float],
    intensity_g_per_kwh: float | None = None,
) -> dict:
    """Build a stage-by-stage overhead trace plus totals.

    ``timings_ms`` carries the wall-clock time for each pipeline phase as
    measured by the orchestrator. We keep wall-clock and energy distinct:
    a stage that's slow because it waited on a remote API doesn't burn
    proportional CPU — that's why per-step energy comes from counts, not
    timings.

    ``mode == "baseline"`` skips adapter + optimizer + LLM costs from the
    headline overhead figure to model what a real production LB does
    today: a constant-time region pick. Returned trace still includes the
    HTTP-routing line so the dashboard can show the contrast.
    """
    intensity = intensity_g_per_kwh if intensity_g_per_kwh is not None else _host_intensity_g_per_kwh()
    stages: list[Stage] = []

    if mode == "baseline":
        # A real production LB: one HTTP routing decision. Constant-time.
        # Reported as a single line so the dashboard contrast is clear:
        # "the strawman's overhead is essentially free; that's the
        # selling point of source-pinning."
        wh = HTTP_REQUEST_WH
        stages.append(Stage(
            label="LB route",
            detail="source-pin · constant-time decision",
            duration_ms=timings_ms.get("optimize_ms", 0.0),
            energy_wh=wh,
            co2_g=_g(wh, intensity),
        ))
        # Fleet routing still hits a DB write for the audit log.
        stages.append(Stage(
            label="Audit write",
            detail="1 row · decisions table",
            duration_ms=timings_ms.get("write_ms", 0.0),
            energy_wh=DB_WRITE_WH,
            co2_g=_g(DB_WRITE_WH, intensity),
        ))
    else:
        # GreenShift pipeline.
        stages.append(Stage(
            label="Slot enumeration",
            detail=f"{slots} (region × hour) candidates",
            duration_ms=timings_ms.get("build_ms", 0.0),
            energy_wh=OPTIMIZER_PER_SLOT_WH * slots * 0.2,  # cheap iteration
            co2_g=_g(OPTIMIZER_PER_SLOT_WH * slots * 0.2, intensity),
        ))
        adapter_wh = HTTP_REQUEST_WH * adapters
        stages.append(Stage(
            label="Adapter hydration",
            detail=f"{adapters} upstreams (most cache-hit)",
            duration_ms=timings_ms.get("hydrate_ms", 0.0),
            energy_wh=adapter_wh,
            co2_g=_g(adapter_wh, intensity),
        ))
        opt_wh = OPTIMIZER_PER_SLOT_WH * slots
        stages.append(Stage(
            label="Optimizer scoring",
            detail=f"{slots} slots scored, marginal estimator",
            duration_ms=timings_ms.get("optimize_ms", 0.0),
            energy_wh=opt_wh,
            co2_g=_g(opt_wh, intensity),
        ))
        stages.append(Stage(
            label="Budget check",
            detail="1 row · budget_ledger lookup",
            duration_ms=timings_ms.get("budget_ms", 0.0),
            energy_wh=DB_READ_WH,
            co2_g=_g(DB_READ_WH, intensity),
        ))
        if llm_called:
            stages.append(Stage(
                label="LLM explanation",
                detail="~500 tokens · provider chain",
                duration_ms=timings_ms.get("explain_ms", 0.0),
                energy_wh=LLM_CALL_WH,
                co2_g=_g(LLM_CALL_WH, intensity),
            ))
        stages.append(Stage(
            label="Audit write",
            detail="1 row · decisions table",
            duration_ms=timings_ms.get("write_ms", 0.0),
            energy_wh=DB_WRITE_WH,
            co2_g=_g(DB_WRITE_WH, intensity),
        ))

    total_wh = sum(s.energy_wh for s in stages)
    total_g = sum(s.co2_g for s in stages)
    total_ms = sum(s.duration_ms for s in stages)

    return {
        "mode": mode,
        "host_intensity_g_per_kwh": intensity,
        "stages": [s.as_dict() for s in stages],
        "total_duration_ms": round(total_ms, 2),
        "total_energy_wh": round(total_wh, 6),
        "total_co2_g": round(total_g, 4),
    }
