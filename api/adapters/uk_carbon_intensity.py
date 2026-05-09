"""UK Carbon Intensity API (NESO) adapter — GB-only carbon intensity.

Public API run by National Energy System Operator (NESO, formerly National
Grid ESO) republishing half-hourly carbon-intensity forecasts and
out-turn ("actual") values for the GB transmission system.

Endpoint:
    ``GET https://api.carbonintensity.org.uk/intensity/{from_iso}/{to_iso}``

Auth: none (CC-BY 4.0).

Granularity: 30-minute settlement periods. We bucket each GB ``CandidateSlot``
to the half-hour entry whose ``from`` falls inside that hour and prefer the
``actual`` reading once it materialises (else we fall back to ``forecast``).

Fields populated (only on ``slot.region == "GB"``):
    * ``intensity_g_per_kwh``       — gCO2-eq per kWh (NESO's headline metric)
    * ``intensity_source``          — set to ``"uk_carbon_intensity"``
    * ``gb_intensity_index``        — NESO's qualitative bucket
                                      (``very low | low | moderate | high | very high``)
    * ``fossil_pct``                — left at 0.0 on purpose. The UK CI API
                                      doesn't expose generation-mix shares, so
                                      keeping ``fossil_pct=0`` lets the marginal
                                      estimator stay on the grid-average path.
    * ``fetched_at``                — UTC now at hydrate time

Failure mode: silent skip per zone (only one zone, GB). On HTTP error we log
a warning and mark every GB slot ``stale=True`` (unless another adapter has
already populated a non-zero intensity).
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from api.adapters import cache
from api.adapters.base import regions
from api.contracts import CandidateSlot

log = logging.getLogger("greenshift.adapter.uk_carbon_intensity")

UK_CI_BASE = "https://api.carbonintensity.org.uk/intensity"
_TTL = 1800  # 30 minutes — NESO publishes new half-hour values every 30 min
_FORECAST_HOURS = 48


def _hour_key(dt: datetime) -> str:
    base = dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return base.replace(minute=0, second=0, microsecond=0).isoformat()


async def _fetch(_zone: str = "GB") -> dict[str, dict[str, Any]]:
    """Return ``{hour_iso_utc: {"value": gCO2/kWh, "index": str}}`` for 48h.

    Half-hour entries that fall inside the same hour are collapsed: the
    on-the-hour reading wins, else the half-past reading is used. ``actual``
    is preferred over ``forecast`` when both are present.
    """
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    end = now + timedelta(hours=_FORECAST_HOURS)
    url = f"{UK_CI_BASE}/{now.strftime('%Y-%m-%dT%H:%MZ')}/{end.strftime('%Y-%m-%dT%H:%MZ')}"
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.get(url, headers={"Accept": "application/json"})
    r.raise_for_status()
    payload: dict[str, Any] = r.json()
    entries: list[dict[str, Any]] = payload.get("data", []) or []

    by_hour: dict[str, dict[str, Any]] = {}
    for entry in entries:
        from_str = entry.get("from")
        if not from_str:
            continue
        try:
            dt = datetime.fromisoformat(from_str.replace("Z", "+00:00"))
        except ValueError:
            continue
        intensity = entry.get("intensity") or {}
        forecast = intensity.get("forecast")
        actual = intensity.get("actual")
        value = actual if actual is not None else forecast
        if value is None:
            continue
        index = intensity.get("index", "") or ""
        key = _hour_key(dt)
        # Prefer the on-the-hour entry. If we've already stored an entry from
        # the half-past mark and this one is HH:00, overwrite.
        existing = by_hour.get(key)
        if existing is None or dt.minute == 0:
            by_hour[key] = {"value": float(value), "index": str(index)}
    return by_hour


async def _get_intensity(zone: str = "GB") -> dict[str, dict[str, Any]]:
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    key = f"uk_ci:gb:{now.isoformat()}"
    return await cache.cached_fetch(key, _TTL, lambda: _fetch(zone))


class UKCarbonIntensityAdapter:
    name = "uk_carbon_intensity"

    def __init__(self, regions_map: dict[str, dict] | None = None) -> None:
        self.regions = regions_map or regions()

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        gb_slots = [s for s in slots if s.region == "GB"]
        if not gb_slots:
            return slots

        mapping: dict[str, dict[str, Any]] = {}
        fetch_failed = False
        try:
            mapping = await _get_intensity("GB")
        except Exception as exc:
            log.warning("uk_carbon_intensity fetch failed: %s", exc)
            fetch_failed = True

        now = datetime.now(timezone.utc)
        for s in gb_slots:
            entry = mapping.get(_hour_key(s.start_time)) if mapping else None
            if entry is None:
                # If fetch failed and nothing else has populated intensity,
                # mark slot stale so downstream logic can flag it.
                if fetch_failed and (s.intensity_g_per_kwh in (0, 0.0)):
                    s.stale = True
                continue
            s.intensity_g_per_kwh = float(entry.get("value", 0.0))
            s.intensity_source = "uk_carbon_intensity"
            s.gb_intensity_index = str(entry.get("index", "") or "")
            # UK CI doesn't expose fossil share — leave fossil_pct as-is so
            # the marginal estimator stays on the grid-average path.
            s.fossil_pct = 0.0
            s.fetched_at = now
        return slots
