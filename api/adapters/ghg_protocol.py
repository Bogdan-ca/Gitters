"""GHG Protocol cross-sector grid emission factors — static fallback adapter.

Source:
  WRI / WBCSD GHG Protocol — Calculation Tools and Guidance
  https://ghgprotocol.org/calculation-tools-and-guidance
  Specifically the "GHG emissions from purchased electricity" workbook
  (cross-sector tool, 2024 update). The workbook ships country-level
  location-based grid emission factors aggregating the most recent
  IEA + national-inventory year available at publication.

License / attribution:
  GHG Protocol calculation tools are published by WRI and WBCSD under a
  CC-BY-style attribution requirement: the figures may be redistributed
  with credit. We surface the source string ``"ghg_protocol_2024"`` on
  every slot we touch so downstream attributions[] can render
  "GHG Protocol (WRI/WBCSD), 2024 cross-sector EF database".

Methodology note:
  These are *location-based*, *generation-based* factors — the average
  carbon intensity of electricity *generated* inside the country boundary,
  not consumption-based (which would adjust for cross-border imports).
  They are annual averages; they do not vary by hour, season, or zone
  within a country. As such they are a static fallback for slots that
  no live source covered, and they sit *behind* every other source: we
  only write ``grid_intensity_annual_g_per_kwh`` if it is currently
  ``None``, so EPA eGRID (US) and any future hourly-derived annual
  averages always win.

This adapter is pure-static: no HTTP, no cache, no failure modes worth
worrying about. ``hydrate`` is still ``async`` to honour the protocol.
"""
from __future__ import annotations

import logging

from api.contracts import CandidateSlot

log = logging.getLogger("greenshift.adapter.ghg_protocol")

_SOURCE = "ghg_protocol_2024"

# Country-level location-based emission factors, gCO2e / kWh.
# Aligned with the GHG Protocol 2024 cross-sector EF database.
# Only non-US regions are populated here — US regions are owned by EPA eGRID
# and we explicitly do not override it.
_FACTORS: dict[str, float] = {
    "DE": 380.0,
    "DK1": 165.0,
    "ES": 175.0,
    "RO": 260.0,
    "FR": 56.0,
    "GB": 207.0,
    "NL": 268.0,
    "BE": 138.0,
    "AT": 110.0,
    "PT": 146.0,
    "IT-NORD": 280.0,
    "PL": 661.0,
    "SE3": 41.0,
    "FI": 79.0,
    "NO2": 32.0,
}


class GHGProtocolFactorsAdapter:
    name = "ghg_protocol_factors"

    def __init__(self) -> None:
        # Nothing to initialise — figures are baked in.
        pass

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        """Fill ``grid_intensity_annual_g_per_kwh`` only where it is None.

        Sitting behind every other annual-EF source means we never clobber
        EPA eGRID (US regions) or any hourly-derived annual fallback that
        ran before us. A region missing from ``_FACTORS`` is left alone.
        """
        filled = 0
        for s in slots:
            if s.grid_intensity_annual_g_per_kwh is not None:
                continue
            factor = _FACTORS.get(s.region)
            if factor is None:
                continue
            s.grid_intensity_annual_g_per_kwh = factor
            s.grid_intensity_annual_source = _SOURCE
            filled += 1

        if filled:
            log.info("ghg_protocol filled %d slot(s) with static annual EF", filled)
        return slots
