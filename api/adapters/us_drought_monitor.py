"""US Drought Monitor adapter — categorical drought severity per US state.

The US Drought Monitor (USDM) is produced weekly by the National Drought
Mitigation Center (NDMC) at the University of Nebraska–Lincoln, in
partnership with USDA and NOAA. It classifies land area into five
escalating drought categories: D0 (abnormally dry) through D4
(exceptional drought). This adapter pulls the most recent week's
state-level area-percent breakdown and assigns each US slot the worst
category covering at least 25% of state area; otherwise it leaves
``drought_status`` as the empty string ("no significant drought").

Endpoint:
  GET https://usdmdataservices.unl.edu/api/StateStatistics/
      GetDroughtSeverityStatisticsByAreaPercent
      ?aoi={state_fips}&startdate={mm/dd/yyyy}&enddate={mm/dd/yyyy}
      &statisticsType=2

No auth required. Data is published under CC-BY (attribute the National
Drought Mitigation Center / U.S. Drought Monitor). The service returns a
JSON array of weekly records that bracket the requested window; we pick
the most recent one and read the ``D0..D4`` area-percent fields.

Method:
  - Worst-first scan (D4, D3, D2, D1, D0); first category whose state
    area share is >= 25% wins. Below the 25% floor we return "" so the
    field correctly conveys "no significant drought" rather than a
    misleading low-severity label.

Cache TTL 86400s (USDM updates weekly; daily refresh is plenty).
Cache key: ``us_drought:{fips}``.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from api.contracts import CandidateSlot

log = logging.getLogger("greenshift.adapter.us_drought_monitor")

USDM_BASE = (
    "https://usdmdataservices.unl.edu/api/StateStatistics/"
    "GetDroughtSeverityStatisticsByAreaPercent"
)
_TTL = 86400  # 1 day — USDM publishes weekly, refresh daily.

# 25% of state area threshold for a category to count as the dominant
# drought signal for the state.
_AREA_THRESHOLD_PCT = 25.0

# Worst → least-severe; first match >= threshold wins.
_CATEGORIES = ("D4", "D3", "D2", "D1", "D0")

# Region → state FIPS (US-only; non-US regions are skipped entirely).
_STATE_FIPS: dict[str, str] = {
    "US-CAL": "06",   # California
    "US-TEX": "48",   # Texas
    "US-NY": "36",    # New York
    "US-MIDA": "42",  # PA representative for the PA-NJ mid-Atlantic zone
    "US-NW": "41",    # OR representative for the OR/WA Northwest zone
}


def _today_mmddyyyy() -> str:
    # USDM API expects mm/dd/yyyy. Use UTC date — the service tolerates
    # either side of midnight and just snaps to the bracketing week.
    return datetime.now(timezone.utc).strftime("%m/%d/%Y")


def _coerce_pct(v: Any) -> float | None:
    """Best-effort numeric coercion — USDM returns numbers as strings."""
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        try:
            return float(v.strip())
        except ValueError:
            return None
    return None


def _pick_status(record: dict[str, Any]) -> str:
    """Worst-first scan; "" if no category clears the 25% floor."""
    for cat in _CATEGORIES:
        pct = _coerce_pct(record.get(cat))
        if pct is not None and pct >= _AREA_THRESHOLD_PCT:
            return cat
    return ""


def _latest_record(payload: Any) -> dict[str, Any] | None:
    """Return the most-recent week's record from the USDM array.

    Records carry a ``MapDate`` (or ``ValidStart``) ISO-ish string; we
    sort lexically as a fallback when a real date parse fails. If the
    payload shape is unexpected, return None and let the caller skip.
    """
    if not isinstance(payload, list) or not payload:
        return None
    rows = [r for r in payload if isinstance(r, dict)]
    if not rows:
        return None

    def _key(r: dict[str, Any]) -> str:
        for k in ("MapDate", "ValidStart", "ValidEnd"):
            v = r.get(k)
            if isinstance(v, str) and v:
                return v
        return ""

    rows.sort(key=_key)
    return rows[-1]


async def _fetch_status(fips: str) -> str | None:
    """Fetch the latest USDM status for one state FIPS.

    Returns the category string (possibly "" for no significant drought)
    on success, or None on any failure so the caller can silent-skip.
    """
    # Lazy imports keep import-time cheap and let the adapter be skipped
    # cleanly in environments without httpx wired up.
    import httpx  # noqa: WPS433

    today = _today_mmddyyyy()
    params = {
        "aoi": fips,
        "startdate": today,
        "enddate": today,
        "statisticsType": "2",
    }
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.get(USDM_BASE, params=params)
    r.raise_for_status()
    payload = r.json()

    rec = _latest_record(payload)
    if rec is None:
        log.warning("us_drought_monitor empty/unexpected payload for FIPS %s", fips)
        return None
    return _pick_status(rec)


async def _get_status(fips: str) -> str | None:
    # Lazy import the cache helper too — keeps the module side-effect free
    # if the cache backend isn't ready.
    from api.adapters import cache  # noqa: WPS433

    return await cache.cached_fetch(
        f"us_drought:{fips}", _TTL,
        lambda: _fetch_status(fips),
    )


class USDroughtMonitorAdapter:
    name = "us_drought_monitor"

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        regions_needed = {s.region for s in slots if s.region in _STATE_FIPS}
        if not regions_needed:
            return slots

        status_by_region: dict[str, str | None] = {}
        for region in regions_needed:
            fips = _STATE_FIPS[region]
            try:
                status_by_region[region] = await _get_status(fips)
            except Exception as exc:  # silent-skip per integration spec
                log.warning(
                    "us_drought_monitor fetch failed for %s (FIPS %s): %s",
                    region, fips, exc,
                )
                status_by_region[region] = None

        for s in slots:
            if s.region not in _STATE_FIPS:
                continue  # never touch non-US slots
            status = status_by_region.get(s.region)
            if status is None:
                continue  # leave whatever was there (default "")
            s.drought_status = status
        return slots
