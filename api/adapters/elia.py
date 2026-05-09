"""Elia (Belgian TSO) generation-mix adapter via Opendatasoft.

Owner: Elia Group — the Belgian state-licensed Transmission System Operator.
Elia publishes near-real-time generation by fuel type through its public
``opendata.elia.be`` portal, which runs on the Opendatasoft v2.1 platform
(same engine REE/RTE/ODRE expose). Data is open under CC-BY 2.0.

Endpoint (we try the real-time dataset first, then fall back to historical):
    GET https://opendata.elia.be/api/explore/v2.1/catalog/datasets/
            ods033/records      # real-time generation per fuel type
    GET https://opendata.elia.be/api/explore/v2.1/catalog/datasets/
            ods032/records      # quarter-hourly historical generation

Auth:       None. CC-BY 2.0, no key required for low volume.
Region:     BE only (lat 50.85, lng 4.35). Every other region is skipped.
Cache:      ``elia:gen_mix:current`` for 900 seconds (15 minutes — Elia's
            quarter-hour cadence).

Fields populated on slots where ``region == "BE"`` (only when the existing
value is the 0.0 default — never clobbers a richer upstream adapter):
    - wind_mw                — sum of every "Wind*" fuel category
    - solar_mw               — "Solar"
    - nuclear_mw             — "Nuclear"
    - fossil_mw              — "Gas" + "Coal" + "Other" (Belgium phased out
                                coal in 2016 but the column may reappear)
    - total_generation_mw    — sum of every fuel type returned

Failure mode: silent skip on any HTTP / parse error.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from api.adapters import cache
from api.adapters.base import regions
from api.contracts import CandidateSlot

log = logging.getLogger("greenshift.adapter.elia")

ELIA_BASE = "https://opendata.elia.be/api/explore/v2.1/catalog/datasets"
_DATASETS = ("ods033", "ods032")  # try real-time first, fall back to historical
_TTL = 900  # 15 minutes — matches Elia's quarter-hour publishing cadence
_LIMIT = 20

# Field-name candidates Opendatasoft has used across the two datasets.
_TIME_FIELDS = ("datetime", "mostrecent", "mostrecentdatetime", "starttime", "datetime_utc")
_FUEL_FIELDS = ("fuel_type", "fueltype", "fuel", "type")
_VALUE_FIELDS = ("quantity_mw", "generationmw", "generation_mw", "value", "mostrecentvalue")


def _num(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _parse_iso(ts: str) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _pick(row: dict[str, Any], names: tuple[str, ...]) -> Any:
    """Return the first value from ``row`` whose key is in ``names``."""
    for n in names:
        if n in row and row[n] is not None:
            return row[n]
    return None


def _classify(fuel: str) -> str | None:
    """Map an Elia fuel-type label to one of our buckets."""
    if not fuel:
        return None
    f = fuel.strip().lower()
    if f.startswith("wind"):
        return "wind"
    if f.startswith("solar") or f == "photovoltaic":
        return "solar"
    if f.startswith("nuclear"):
        return "nuclear"
    if f in ("gas", "natural gas", "ccgt", "ocgt", "coal", "lignite", "fuel", "oil", "other"):
        return "fossil"
    if "gas" in f or "coal" in f:
        return "fossil"
    return None


async def _fetch_dataset(dataset: str) -> list[dict[str, Any]]:
    """Single-call Opendatasoft fetch for ``dataset``. Returns raw rows."""
    import httpx

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    # Quote the date literal per Opendatasoft v2.1 — handled by httpx encoding.
    where = f"datetime>=date'{today}'"
    params = {
        "where": where,
        "order_by": "datetime desc",
        "limit": str(_LIMIT),
    }
    url = f"{ELIA_BASE}/{dataset}/records"
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.get(url, params=params)
    r.raise_for_status()
    payload: dict[str, Any] = r.json()
    rows = payload.get("results") or payload.get("records") or []
    if not isinstance(rows, list):
        return []
    # Some Opendatasoft variants wrap each row as {"record": {"fields": {...}}}.
    out: list[dict[str, Any]] = []
    for entry in rows:
        if not isinstance(entry, dict):
            continue
        if "fields" in entry and isinstance(entry["fields"], dict):
            out.append(entry["fields"])
        elif "record" in entry and isinstance(entry["record"], dict):
            rec = entry["record"]
            if isinstance(rec.get("fields"), dict):
                out.append(rec["fields"])
            else:
                out.append(rec)
        else:
            out.append(entry)
    return out


def _latest_mix(rows: list[dict[str, Any]]) -> dict[str, float] | None:
    """Bucket the latest hour of rows into wind/solar/nuclear/fossil/total.

    Elia returns one row per (fuel_type, timestamp). We pick the most-recent
    timestamp present in the response and sum every row that matches it.
    """
    if not rows:
        return None

    # Annotate each row with its parsed UTC timestamp.
    annotated: list[tuple[datetime, dict[str, Any]]] = []
    for row in rows:
        ts_raw = _pick(row, _TIME_FIELDS)
        if not isinstance(ts_raw, str):
            continue
        dt = _parse_iso(ts_raw)
        if dt is None:
            continue
        annotated.append((dt, row))
    if not annotated:
        return None

    annotated.sort(key=lambda x: x[0], reverse=True)
    latest_ts = annotated[0][0]
    latest_rows = [r for ts, r in annotated if ts == latest_ts]

    buckets = {"wind": 0.0, "solar": 0.0, "nuclear": 0.0, "fossil": 0.0, "total": 0.0}
    matched = 0
    for row in latest_rows:
        fuel = _pick(row, _FUEL_FIELDS)
        if not isinstance(fuel, str):
            continue
        mw = _num(_pick(row, _VALUE_FIELDS))
        if mw is None:
            continue
        bucket = _classify(fuel)
        if bucket is not None:
            buckets[bucket] += mw
        buckets["total"] += mw
        matched += 1

    if matched == 0:
        return None
    return buckets


async def _fetch_with_fallback() -> dict[str, float]:
    """Try ods033, fall back to ods032; silent-skip on second failure."""
    for dataset in _DATASETS:
        try:
            rows = await _fetch_dataset(dataset)
        except Exception as exc:
            log.info("elia %s fetch failed (%s) — trying next dataset", dataset, exc)
            continue
        mix = _latest_mix(rows)
        if mix is not None:
            return mix
        log.info("elia %s returned no usable rows", dataset)
    return {}


async def _get_mix() -> dict[str, float]:
    return await cache.cached_fetch("elia:gen_mix:current", _TTL, _fetch_with_fallback)


class EliaAdapter:
    name = "elia"

    def __init__(self, regions_map: dict[str, dict] | None = None) -> None:
        self.regions = regions_map or regions()

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        if not any(s.region == "BE" for s in slots):
            return slots

        try:
            mix = await _get_mix()
        except Exception as exc:
            log.warning("elia cached fetch failed: %s", exc)
            return slots

        if not mix:
            return slots

        fetched_at = datetime.now(timezone.utc)
        for s in slots:
            if s.region != "BE":
                continue
            if s.wind_mw == 0.0:
                s.wind_mw = mix.get("wind", 0.0)
            if s.solar_mw == 0.0:
                s.solar_mw = mix.get("solar", 0.0)
            if s.nuclear_mw == 0.0:
                s.nuclear_mw = mix.get("nuclear", 0.0)
            if s.fossil_mw == 0.0:
                s.fossil_mw = mix.get("fossil", 0.0)
            if s.total_generation_mw == 0.0:
                s.total_generation_mw = mix.get("total", 0.0)
            if s.fetched_at is None:
                s.fetched_at = fetched_at
        return slots
