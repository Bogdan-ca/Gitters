"""ERCOT public dashboard fuel-mix adapter (US-TEX only).

Source URL:
    GET https://www.ercot.com/api/1/services/read/dashboards/fuel-mix.json

Owner:   Electric Reliability Council of Texas (ERCOT) — the ISO that
         operates the Texas Interconnection. The dashboard JSON powers the
         public "Fuel Mix" widget on ercot.com and is refreshed every few
         minutes during real-time operations.
License: ERCOT Terms — free reuse with attribution. The dashboard data is
         published as public information; no auth or registration required.

Method: pull the latest snapshot of the fuel-mix dashboard JSON, walk into
``payload["data"]`` (a dict-of-dicts keyed by date then HH:MM), pick the
most-recent date and the most-recent time inside it, then map ERCOT's
technology buckets onto the CandidateSlot generation-mix fields:

    wind_mw            = "Wind"
    solar_mw           = "Solar"
    nuclear_mw         = "Nuclear"
    fossil_mw          = "Coal and Lignite" + "Natural Gas" + "Other"
    total_generation_mw = sum of every reported category

Only ``region == "US-TEX"`` is touched. ERCOT publishes a single live
snapshot ("now"), so the live snapshot pipeline — which builds one slot per
region for the current floor-hour — gets exactly one update per region per
fetch. We OVERRIDE EIA's hourly numbers for US-TEX because EIA is
1-hour-late while ERCOT is near-real-time.

The dashboard payload shape has shifted across ERCOT website versions; we
walk it defensively and silent-skip on any mismatch. Cache TTL 300s.
Cache key: ``ercot:fuel_mix:current``.
"""
from __future__ import annotations

import logging
from typing import Any

from api.contracts import CandidateSlot

log = logging.getLogger("greenshift.adapter.ercot")

ERCOT_URL = "https://www.ercot.com/api/1/services/read/dashboards/fuel-mix.json"
_TTL = 300  # 5 min — ERCOT dashboard refresh cadence.
_CACHE_KEY = "ercot:fuel_mix:current"
_REGION = "US-TEX"

# ERCOT technology label → CandidateSlot bucket. Anything reported but not
# listed here still contributes to ``total_generation_mw`` (see _summarize).
_WIND_LABELS = {"Wind"}
_SOLAR_LABELS = {"Solar"}
_NUCLEAR_LABELS = {"Nuclear"}
_FOSSIL_LABELS = {"Coal and Lignite", "Natural Gas", "Other"}


async def _fetch_payload() -> dict[str, Any] | None:
    """One HTTP GET to ERCOT. Lazy import; returns None on any failure."""
    try:
        import httpx
    except Exception as exc:  # pragma: no cover — httpx is in requirements
        log.warning("ercot httpx import failed: %s", exc)
        return None
    try:
        async with httpx.AsyncClient(timeout=20) as c:
            r = await c.get(ERCOT_URL, headers={"Accept": "application/json"})
        r.raise_for_status()
        return r.json()
    except Exception as exc:
        log.warning("ercot fetch failed: %s", exc)
        return None


def _latest_reading(payload: dict[str, Any] | None) -> dict[str, float] | None:
    """Walk ``payload["data"]`` to the most-recent {label: mw} reading.

    Defensive: ``data`` may be a dict-of-dicts (date → time → labels) or in
    older revisions a flat dict (time → labels). We try the nested form
    first, then fall back. Any unexpected shape returns None and the caller
    silent-skips.
    """
    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    if not isinstance(data, dict) or not data:
        log.warning("ercot payload missing 'data' dict")
        return None

    # Branch 1 — nested {date: {time: {label: mw}}}.
    nested_keys = sorted(k for k in data.keys() if isinstance(k, str))
    if not nested_keys:
        return None
    for date_key in reversed(nested_keys):
        day = data.get(date_key)
        if not isinstance(day, dict) or not day:
            continue
        # If every value of `day` is itself a dict whose values are numbers,
        # this is the time-of-day layer.
        time_keys = [k for k in day.keys() if isinstance(k, str)]
        if not time_keys:
            continue
        # Heuristic — the nested layer's values are dicts (label → mw). The
        # flat layer's values are numbers.
        sample = day[time_keys[0]]
        if isinstance(sample, dict):
            time_keys.sort()
            latest = day.get(time_keys[-1])
            if isinstance(latest, dict):
                return _coerce_numeric(latest)
        elif isinstance(sample, (int, float)):
            # Flat shape — the day itself is already {label: mw}.
            return _coerce_numeric(day)
    log.warning("ercot payload had no usable date/time entries")
    return None


def _coerce_numeric(row: dict[str, Any]) -> dict[str, float]:
    """Filter ``row`` to numeric values only, casting to float."""
    out: dict[str, float] = {}
    for k, v in row.items():
        if not isinstance(k, str):
            continue
        if isinstance(v, bool):
            # bool is a subclass of int — exclude it explicitly.
            continue
        if isinstance(v, (int, float)):
            out[k] = float(v)
    return out


def _summarize(reading: dict[str, float]) -> dict[str, float]:
    """Bucket the latest reading into wind/solar/nuclear/fossil/total."""
    wind = sum(v for k, v in reading.items() if k in _WIND_LABELS)
    solar = sum(v for k, v in reading.items() if k in _SOLAR_LABELS)
    nuclear = sum(v for k, v in reading.items() if k in _NUCLEAR_LABELS)
    fossil = sum(v for k, v in reading.items() if k in _FOSSIL_LABELS)
    total = sum(reading.values())
    return {
        "wind": float(wind),
        "solar": float(solar),
        "nuclear": float(nuclear),
        "fossil": float(fossil),
        "total": float(total),
    }


async def _get_summary() -> dict[str, float] | None:
    """Cached fetch + summarize. Lazy-imports the cache module."""
    try:
        from api.adapters import cache
    except Exception as exc:  # pragma: no cover
        log.warning("ercot cache import failed: %s", exc)
        return None

    async def _fetcher() -> dict[str, float] | None:
        payload = await _fetch_payload()
        reading = _latest_reading(payload)
        if reading is None:
            return None
        return _summarize(reading)

    try:
        return await cache.cached_fetch(_CACHE_KEY, _TTL, _fetcher)
    except Exception as exc:
        log.warning("ercot cached fetch failed: %s", exc)
        return None


class ERCOTAdapter:
    name = "ercot"

    def __init__(self, regions_map: dict[str, dict] | None = None) -> None:
        # Lazy import keeps the adapter importable even if regions.json
        # loading misbehaves; we only ever consult ``s.region`` directly.
        try:
            from api.adapters.base import regions
            self.regions = regions_map or regions()
        except Exception:
            self.regions = regions_map or {}

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        # Skip every other region — only US-TEX is in scope.
        if not any(s.region == _REGION for s in slots):
            return slots

        summary = await _get_summary()
        if not summary:
            return slots

        # Override EIA's 1-hour-late numbers with ERCOT's near-real-time
        # reading on every US-TEX slot we see. The live-snapshot pipeline
        # only builds one US-TEX slot ("now"), so this writes to that
        # current floor-hour slot.
        for s in slots:
            if s.region != _REGION:
                continue
            s.wind_mw = summary["wind"]
            s.solar_mw = summary["solar"]
            s.nuclear_mw = summary["nuclear"]
            s.fossil_mw = summary["fossil"]
            s.total_generation_mw = summary["total"]
        return slots
