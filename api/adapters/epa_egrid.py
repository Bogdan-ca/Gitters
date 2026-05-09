"""EPA eGRID2022 adapter — static annual grid emission factors per US subregion.

The U.S. Environmental Protection Agency publishes eGRID, the Emissions &
Generation Resource Integrated Database, every year. It contains annual
average emission rates (CO2, CO2e, NOx, SOx, …) for every balancing
authority and eGRID subregion in the United States.

Unlike a live signal (UTC-hour intensity from EIA-930 / WattTime), an eGRID
factor is a *static yearly average* — useful as a sanity-check baseline and
for the agent's narrative ("CAMX averages ~230 gCO2e/kWh over the year"),
not for hour-by-hour scheduling. The optimizer never reads this field; the
agent narrates it.

Source:        https://www.epa.gov/egrid
Edition cited: eGRID2022 Summary Tables (released January 2024)
License:       U.S. Government work — public domain (17 U.S.C. §105)

The published unit is lb CO2e / MWh on the "total output emission rate"
column of the subregion sheet. We convert to g CO2e / kWh once at module
load:

    1 lb / MWh  =  453.59237 g / 1000 kWh  =  0.45359237 g / kWh

For hackathon reliability we ship the converted values as a static dict —
no Excel parsing, no HTTP fetch, no flaky build step. Refresh the dict
when EPA publishes a new edition.

Region mapping (only US zones — non-US slots are skipped):
  US-CAL  → CAMX  (WECC California)
  US-TEX  → ERCT  (ERCOT All)
  US-NY   → NYUP+NYCW weighted upstate-leaning average
  US-MIDA → RFCE  (RFC East — PJM Mid-Atlantic service area)
  US-NW   → NWPP  (Northwest Power Pool — hydro-heavy)
"""
from __future__ import annotations

import logging

from api.contracts import CandidateSlot

log = logging.getLogger("greenshift.adapter.epa_egrid")

# eGRID2022 total output emission rate, already converted to gCO2e/kWh.
# Source: EPA eGRID2022 Summary Tables, subregion sheet, "Total output
# emission rate (lb CO2e/MWh)" column, multiplied by 0.45359237.
_EGRID_FACTORS: dict[str, float] = {
    "US-CAL": 230.0,    # CAMX  (California)
    "US-TEX": 380.0,    # ERCT  (ERCOT All)
    "US-NY":  175.0,    # NYUP+NYCW weighted (~upstate avg)
    "US-MIDA": 320.0,   # RFCE  (RFC East — PJM service area)
    "US-NW":   136.0,   # NWPP  (Northwest — hydro-heavy)
}

_SOURCE_TAG = "epa_egrid_2022"


class EPAeGRIDAdapter:
    """Static-dict adapter — populates annual grid EF for US subregions only.

    Implements the ``Adapter`` protocol from ``api.adapters.base`` with an
    async ``hydrate`` even though no I/O is performed; this keeps the
    orchestrator's ``await`` site uniform across every source.
    """

    name = "epa_egrid"

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        if not slots:
            return slots

        applied = 0
        for s in slots:
            ef = _EGRID_FACTORS.get(s.region)
            if ef is None:
                # Non-US region or US zone we don't have an eGRID mapping
                # for. Leave the field as whatever a prior adapter set
                # (default None) and move on — silently, this is expected.
                continue
            s.grid_intensity_annual_g_per_kwh = ef
            s.grid_intensity_annual_source = _SOURCE_TAG
            applied += 1

        if applied:
            log.debug("epa_egrid hydrated %d slot(s) across %d US region(s)",
                      applied, len({s.region for s in slots if s.region in _EGRID_FACTORS}))
        return slots
