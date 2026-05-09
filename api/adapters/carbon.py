"""ElectricityMaps adapter — carbon intensity + fossil share (spec §4.1).

Required adapter. Endpoints used:

  GET /carbon-intensity/forecast?zone={zone}    — hourly intensity, free tier OK
  GET /power-breakdown/forecast?zone={zone}     — paid tier only (401 on free)
  GET /power-breakdown/latest?zone={zone}       — single snapshot, free tier OK

The free tier does not include fossilFuelPercentage anywhere. Strategy:

  1. Hourly carbon intensity comes from /carbon-intensity/forecast.
  2. Fossil share comes from /power-breakdown/forecast if available.
     If that 401s (free tier), we fall back to /power-breakdown/latest and
     broadcast the single current-hour fossil share across every slot of
     that zone — coarse but honest, and documented on the trade-offs slide.
  3. The two calls are independent: losing one does not poison the other.

Cache TTL 3600s. On total carbon-intensity failure, slots are marked
stale=True with intensity_source="fallback" and a conservative 350 gCO2/kWh.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import Any

import httpx

from api.adapters import cache
from api.adapters.base import regions, round_hour
from api.contracts import CandidateSlot

log = logging.getLogger("greenshift.adapter.electricitymaps")

EMAPS_BASE = "https://api.electricitymap.org/v3"
_TTL = 3600  # 1 hour
_FALLBACK_INTENSITY = 350.0  # European average, conservative
_FALLBACK_FOSSIL = 40.0
_FOSSIL_KEYS = ("coal", "gas", "oil", "unknown")


def _token() -> str | None:
    return os.getenv("ELECTRICITYMAPS_TOKEN")


def _hour_key(dt: datetime) -> str:
    return round_hour(dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).isoformat()


def _fossil_pct_from_breakdown(entry: dict[str, Any]) -> float:
    breakdown = entry.get("powerProductionBreakdown") or entry.get("powerConsumptionBreakdown") or {}
    total = sum(float(v) for v in breakdown.values() if isinstance(v, (int, float)) and v > 0)
    if total <= 0:
        return 0.0
    fossil = sum(float(breakdown.get(k, 0) or 0) for k in _FOSSIL_KEYS)
    return max(0.0, min(100.0, 100.0 * fossil / total))


def _merge_intensity_and_breakdown(
    intensity_payload: dict[str, Any],
    breakdown_payload: dict[str, Any],
) -> dict[str, dict[str, float]]:
    """Return {hour_iso: {carbonIntensity, fossilPct}}.

    Indexed by hour-floored UTC ISO timestamp so callers can look up by slot
    start time without tz-confusion. Forecast payloads from EMaps have either
    a top-level ``forecast`` array or a ``data`` array of records with a
    ``datetime`` and ``carbonIntensity`` field.
    """
    by_hour: dict[str, dict[str, float]] = {}
    intensity_records = intensity_payload.get("forecast") or intensity_payload.get("data") or []
    if not intensity_records and "carbonIntensity" in intensity_payload:
        # Single-shot /latest response.
        intensity_records = [intensity_payload]
    for rec in intensity_records:
        ts = rec.get("datetime") or rec.get("forecastTime")
        ci = rec.get("carbonIntensity")
        if ts is None or ci is None:
            continue
        try:
            dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except ValueError:
            continue
        by_hour[_hour_key(dt)] = {"carbonIntensity": float(ci), "fossilPct": 0.0}

    breakdown_records = breakdown_payload.get("forecast") or breakdown_payload.get("data") or []
    if not breakdown_records and (
        "powerConsumptionBreakdown" in breakdown_payload
        or "powerProductionBreakdown" in breakdown_payload
    ):
        breakdown_records = [breakdown_payload]
    for rec in breakdown_records:
        ts = rec.get("datetime") or rec.get("forecastTime")
        if ts is None:
            continue
        try:
            dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except ValueError:
            continue
        key = _hour_key(dt)
        if key not in by_hour:
            continue
        by_hour[key]["fossilPct"] = _fossil_pct_from_breakdown(rec)
    return by_hour


async def _fetch_carbon_intensity(zone: str) -> dict[str, dict[str, float]]:
    """Hourly carbon intensity. Required call — must succeed for the zone."""
    token = _token()
    if not token:
        raise RuntimeError("ELECTRICITYMAPS_TOKEN not set")
    async with httpx.AsyncClient(timeout=30) as c:
        ci_resp = await c.get(
            f"{EMAPS_BASE}/carbon-intensity/forecast",
            headers={"auth-token": token}, params={"zone": zone},
        )
    ci_resp.raise_for_status()
    return _merge_intensity_and_breakdown(ci_resp.json(), {})


async def _fetch_breakdown_forecast(zone: str) -> dict[str, float]:
    """Per-hour fossil share. Paid tier only — caller treats 401 as 'no data'."""
    token = _token()
    if not token:
        raise RuntimeError("ELECTRICITYMAPS_TOKEN not set")
    async with httpx.AsyncClient(timeout=30) as c:
        pb_resp = await c.get(
            f"{EMAPS_BASE}/power-breakdown/forecast",
            headers={"auth-token": token}, params={"zone": zone},
        )
    pb_resp.raise_for_status()
    payload = pb_resp.json()
    records = payload.get("forecast") or payload.get("data") or []
    out: dict[str, float] = {}
    for rec in records:
        ts = rec.get("datetime") or rec.get("forecastTime")
        if ts is None:
            continue
        try:
            dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except ValueError:
            continue
        out[_hour_key(dt)] = _fossil_pct_from_breakdown(rec)
    return out


async def _fetch_breakdown_latest(zone: str) -> float | None:
    """Single current-hour fossil share. Works on the free tier.

    Returned value is broadcast across the forecast horizon so the optimizer
    always has *something* to threshold against, even though we don't know
    how the mix shifts hour by hour without paid forecast access.
    """
    token = _token()
    if not token:
        raise RuntimeError("ELECTRICITYMAPS_TOKEN not set")
    async with httpx.AsyncClient(timeout=30) as c:
        pb_resp = await c.get(
            f"{EMAPS_BASE}/power-breakdown/latest",
            headers={"auth-token": token}, params={"zone": zone},
        )
    pb_resp.raise_for_status()
    return _fossil_pct_from_breakdown(pb_resp.json())


async def _get_carbon_intensity(emaps_zone: str) -> dict[str, dict[str, float]]:
    return await cache.cached_fetch(
        f"emaps:ci:{emaps_zone}", _TTL,
        lambda: _fetch_carbon_intensity(emaps_zone),
    )


async def _get_fossil_forecast(emaps_zone: str) -> dict[str, float]:
    return await cache.cached_fetch(
        f"emaps:pb-forecast:{emaps_zone}", _TTL,
        lambda: _fetch_breakdown_forecast(emaps_zone),
    )


async def _get_fossil_latest(emaps_zone: str) -> float | None:
    return await cache.cached_fetch(
        f"emaps:pb-latest:{emaps_zone}", _TTL,
        lambda: _fetch_breakdown_latest(emaps_zone),
    )


# Legacy alias kept for backward compat with the old prewarm/forecast() helper
# below; it now returns intensity-only data (no fossil share merged in).
async def _get_forecast(emaps_zone: str) -> dict[str, dict[str, float]]:
    return await _get_carbon_intensity(emaps_zone)


# --- Unified adapter (integration spec §3) ---------------------------------


class ElectricityMapsAdapter:
    name = "electricitymaps"

    def __init__(self, regions_map: dict[str, dict] | None = None) -> None:
        self.regions = regions_map or regions()

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        zones_needed = {s.region for s in slots if s.region in self.regions}

        ci_by_region: dict[str, dict[str, dict[str, float]]] = {}
        # Per-hour fossil share if /power-breakdown/forecast is reachable
        # (paid tier). Otherwise empty and we fall back to current-hour.
        pb_forecast_by_region: dict[str, dict[str, float]] = {}
        # Single current-hour fossil share per zone, broadcast across all
        # forecast hours when per-hour data is unavailable.
        pb_latest_by_region: dict[str, float | None] = {}

        for region in zones_needed:
            zone = self.regions[region]["emaps"]
            try:
                ci_by_region[region] = await _get_carbon_intensity(zone)
            except Exception as exc:
                log.warning("electricitymaps carbon-intensity fetch failed for %s: %s", region, exc)
                ci_by_region[region] = {}

            try:
                pb_forecast_by_region[region] = await _get_fossil_forecast(zone)
            except Exception as exc:
                # 401 on free tier is expected — log at INFO so it doesn't
                # spam WARNING during a normal hackathon run.
                log.info("electricitymaps power-breakdown forecast unavailable for %s: %s", region, exc)
                pb_forecast_by_region[region] = {}

            try:
                pb_latest_by_region[region] = await _get_fossil_latest(zone)
            except Exception as exc:
                log.warning("electricitymaps power-breakdown latest failed for %s: %s", region, exc)
                pb_latest_by_region[region] = None

        now = datetime.now(timezone.utc)
        for s in slots:
            ci_map = ci_by_region.get(s.region, {})
            entry = ci_map.get(_hour_key(s.start_time))
            if entry is None:
                # No carbon intensity for this hour — conservative fallback.
                s.intensity_g_per_kwh = _FALLBACK_INTENSITY
                s.fossil_pct = _FALLBACK_FOSSIL
                s.intensity_source = "fallback"
                s.stale = True
                continue
            s.intensity_g_per_kwh = entry["carbonIntensity"]

            # Per-hour fossil share if available, else broadcast current-hour
            # snapshot, else 0 (which keeps the marginal estimator on the
            # grid-average path — conservative).
            pb_forecast = pb_forecast_by_region.get(s.region, {})
            per_hour_fossil = pb_forecast.get(_hour_key(s.start_time))
            if per_hour_fossil is not None:
                s.fossil_pct = per_hour_fossil
            elif pb_latest_by_region.get(s.region) is not None:
                s.fossil_pct = pb_latest_by_region[s.region]
            else:
                s.fossil_pct = 0.0
            s.intensity_source = "electricitymaps"
            s.fetched_at = now
        return slots


# --- Legacy module-level helpers (kept until orchestrator is rewired) -------


async def latest(zone: str) -> dict[str, Any]:
    """Single-zone latest snapshot. Used by the legacy orchestrator path."""

    async def _fetch() -> dict[str, Any]:
        token = _token()
        if not token:
            return {
                "zone": zone,
                "carbonIntensity": _FALLBACK_INTENSITY,
                "fossilFuelPercentage": _FALLBACK_FOSSIL,
                "source": "fallback",
            }
        async with httpx.AsyncClient(timeout=30) as c:
            ci = await c.get(
                f"{EMAPS_BASE}/carbon-intensity/latest",
                headers={"auth-token": token}, params={"zone": zone},
            )
            pb = await c.get(
                f"{EMAPS_BASE}/power-breakdown/latest",
                headers={"auth-token": token}, params={"zone": zone},
            )
        ci.raise_for_status()
        pb.raise_for_status()
        ci_json = ci.json()
        return {
            "zone": zone,
            "carbonIntensity": float(ci_json.get("carbonIntensity", _FALLBACK_INTENSITY)),
            "fossilFuelPercentage": _fossil_pct_from_breakdown(pb.json()),
            "source": "electricitymaps",
        }

    return await cache.cached_fetch(f"emaps:latest:{zone}", _TTL, _fetch)


async def forecast(zone: str) -> list[dict[str, Any]]:
    """24h forecast list. Used by prewarm / legacy callers."""
    try:
        merged = await _get_forecast(zone)
    except Exception as exc:
        log.warning("electricitymaps forecast() failed for %s: %s", zone, exc)
        return []
    return [
        {"datetime": ts, "carbonIntensity": v["carbonIntensity"], "fossilPct": v.get("fossilPct", 0.0)}
        for ts, v in sorted(merged.items())
    ]
