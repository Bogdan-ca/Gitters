"""UN Global E-waste Monitor 2024 adapter — US e-waste fallback (static).

Source: UN Global E-waste Monitor 2024 (UNITAR / ITU).
URL:    https://globalewaste.org
License: free with attribution to UNITAR / ITU. Cite the GEM 2024 report.
Year cited: 2024 (latest GEM, covering reference year 2022 statistics).

Methodology (UNITAR / ITU GEM 2024):
- ``kg_per_capita`` is reported national e-waste *generated* per inhabitant,
  derived from product Put-on-Market data and average lifespan distributions
  by EEE category (UNU-keys).
- ``recycling_pct`` is the share of generated e-waste that is documented as
  formally collected and environmentally-sound recycled (the GEM "formal
  collection rate"). Informal / undocumented flows are excluded.

Eurostat covers EU regions with sub-national resolution and richer recovery
statistics, so this adapter only owns the US fallback. The values are
country-level for the United States and shared across all five US balancing
authorities — there is no published BA-level breakdown.

Pure-static, no HTTP, no cache. The hydrate() coroutine is async only to
match the Adapter protocol; it never awaits anything.

Adapter contract: writes only ``ewaste_recycling_pct`` and
``ewaste_kg_per_capita`` on each slot, and *only* when those fields are
still None — so an upstream Eurostat hydrate (run earlier for EU regions)
is never overwritten.
"""
from __future__ import annotations

import logging

from api.contracts import CandidateSlot

log = logging.getLogger("greenshift.adapter.un_ewaste")

# UN GEM 2024 — United States. Country-level figures, replicated across the
# five US balancing-authority regions GreenShift schedules into.
_UN_EWASTE: dict[str, dict[str, float]] = {
    "US-CAL":  {"recycling_pct": 15.0, "kg_per_capita": 21.0},
    "US-TEX":  {"recycling_pct": 15.0, "kg_per_capita": 21.0},
    "US-NY":   {"recycling_pct": 15.0, "kg_per_capita": 21.0},
    "US-MIDA": {"recycling_pct": 15.0, "kg_per_capita": 21.0},
    "US-NW":   {"recycling_pct": 15.0, "kg_per_capita": 21.0},
}


class UNGlobalEwasteMonitorAdapter:
    name = "un_ewaste"

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        filled = 0
        for s in slots:
            row = _UN_EWASTE.get(s.region)
            if row is None:
                continue
            # Only populate when the field is still unset, so Eurostat (EU)
            # always wins over this US-only fallback if both ever overlap.
            if s.ewaste_recycling_pct is None:
                s.ewaste_recycling_pct = row["recycling_pct"]
                filled += 1
            if s.ewaste_kg_per_capita is None:
                s.ewaste_kg_per_capita = row["kg_per_capita"]
                filled += 1
        if filled:
            log.debug("un_ewaste hydrated %d e-waste fields across %d slots", filled, len(slots))
        return slots
