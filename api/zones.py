"""Geographic zone aggregation.

The dashboard counters and the LLM payload group decisions by *zone* — a
super-region covering 2-5 country bidding zones — instead of by individual
country. One data point ("EU Central", "EU North", ...) is the natural unit
when you're routing across a continent: it smooths out single-country noise,
matches how cloud providers actually carve up their footprint, and prevents
the saved-pct headline from being driven by one outlier hour in one country.

Zones are intentionally disjoint: every region code maps to exactly one zone
so totals don't double-count. Unknown regions fall back to ``"OTHER"``.
"""
from __future__ import annotations

from typing import Iterable

# Disjoint zone partition. Picked so each zone is a coherent grid neighbourhood:
#   - shared synchronous area (Continental Europe / Nordic / GB are separate)
#   - similar generation mix (Iberia=hydro+solar, Nordic=hydro+nuclear, etc.)
#   - similar interconnect topology
ZONE_OF: dict[str, str] = {
    # Nordic synchronous area — heavy hydro + nuclear, very clean.
    "SE3": "EU North",
    "FI":  "EU North",
    "NO2": "EU North",
    "DK1": "EU North",

    # Iberia — Atlantic-facing, wind + solar dominated.
    "ES":  "EU South-West",
    "PT":  "EU South-West",

    # Western continental — France's nuclear fleet anchors this.
    "FR":  "EU West",
    "BE":  "EU West",
    "NL":  "EU West",

    # Central — gas-leaning baseload with growing renewables.
    "DE":  "EU Central",
    "PL":  "EU Central",
    "AT":  "EU Central",

    # Southern — Italian peninsula.
    "IT-NORD": "EU South",
    "RO":      "EU South",

    # GB — its own synchronous island, separate market.
    "GB":  "GB",

    # North America — kept as their own zones so US tiles don't get folded
    # into European totals.
    "US-CAL":  "US West",
    "US-NW":   "US West",
    "US-TEX":  "US Central",
    "US-MIDA": "US East",
    "US-NY":   "US East",
}


def zone_of(region: str | None) -> str:
    """Return the zone label for ``region``. Unknown codes -> ``"OTHER"``."""
    if not region:
        return "OTHER"
    return ZONE_OF.get(region, "OTHER")


def aggregate_by_zone(regions: Iterable[str]) -> dict[str, int]:
    """Count region occurrences and roll them up into zone counts."""
    out: dict[str, int] = {}
    for r in regions:
        z = zone_of(r)
        out[z] = out.get(z, 0) + 1
    return out
