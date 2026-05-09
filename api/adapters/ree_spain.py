"""Red Eléctrica de España (REE) generation-mix adapter.

Owner: Red Eléctrica de España S.A. — the Spanish state-owned Transmission
System Operator. The ``apidatos.ree.es`` portal publishes peninsular
generation by technology as open data, no auth required.

Endpoint:
    GET https://apidatos.ree.es/en/datos/generacion/estructura-generacion
        ?start_date=...&end_date=...&time_trunc={hour|day}
        &geo_limit=peninsular&geo_ids=8741

Fields populated (only when ``region == "ES"``):
    wind_mw, solar_mw (PV + thermal), nuclear_mw, fossil_mw, total_generation_mw

We *only* overwrite when the current value is 0.0, so that the ENTSO-E
generation adapter wins whenever it produced something — REE is the
no-credentials fallback for Spain.

Failure mode — REE's apidatos endpoint is famously flaky and frequently
returns HTTP 400 even for well-formed requests. Strategy:
    1. Try ``time_trunc=hour`` first.
    2. On HTTP 400 / any error, fall back to ``time_trunc=day`` (daily mean
       broadcast over every hour of the day).
    3. If the fallback also fails, silent-skip the entire adapter — slots
       keep whatever the upstream ENTSO-E adapter wrote (or zeros).

Logger: ``greenshift.adapter.ree_spain``.
"""
from __future__ import annotations

import logging
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from api.adapters import cache
from api.adapters.base import regions
from api.contracts import CandidateSlot

log = logging.getLogger("greenshift.adapter.ree_spain")

REE_BASE = "https://apidatos.ree.es/en/datos/generacion/estructura-generacion"
_TTL = 3600
_HISTORY_HOURS = 6      # small look-back so "now" slots can find a value
_FORECAST_HOURS = 48

# Technology title → CandidateSlot bucket. REE returns each technology as a
# separate ``included`` entry; we sum within bucket.
_WIND_TITLES = {"Wind"}
_SOLAR_TITLES = {"Solar photovoltaic", "Solar thermal"}
_NUCLEAR_TITLES = {"Nuclear"}
_FOSSIL_TITLES = {
    "Combined cycle",
    "Coal",
    "Diesel engines",
    "Gas turbine",
    "Steam turbine",
    "Cogeneration",
}


def _hour_key(dt: datetime) -> str:
    base = dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return base.replace(minute=0, second=0, microsecond=0).isoformat()


def _parse_iso_to_utc_hour(raw: str) -> str | None:
    """Parse REE's '2026-05-08T00:00:00.000+02:00' to a UTC hour key.

    REE serves CEST/CET timestamps — converting to UTC is mandatory.
    Sub-hour samples (REE sometimes returns 15-min granularity) are
    floored to the hour.
    """
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt_utc = dt.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
    return dt_utc.isoformat()


async def _fetch_one(time_trunc: str, start: datetime, end: datetime) -> dict[str, Any]:
    """Single REE call. Caller handles error / fallback logic."""
    params = {
        "start_date": start.strftime("%Y-%m-%dT%H:%M"),
        "end_date": end.strftime("%Y-%m-%dT%H:%M"),
        "time_trunc": time_trunc,
        "geo_limit": "peninsular",
        "geo_ids": "8741",
    }
    headers = {"Accept": "application/json"}
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.get(REE_BASE, params=params, headers=headers)
    r.raise_for_status()
    return r.json()


def _payload_to_hourly(payload: dict[str, Any], time_trunc: str) -> dict[str, dict[str, float]]:
    """Collapse REE's per-technology series into ``{hour_iso_utc: {bucket: mw}}``.

    Buckets: wind / solar / nuclear / fossil / total.
    For ``time_trunc=day`` we broadcast the daily value to every hour of the
    UTC day (best-effort fallback shape).
    """
    out: dict[str, dict[str, float]] = defaultdict(
        lambda: {"wind": 0.0, "solar": 0.0, "nuclear": 0.0, "fossil": 0.0, "total": 0.0}
    )
    included = payload.get("included") or []
    for entry in included:
        attrs = entry.get("attributes") or {}
        title = attrs.get("title") or ""
        values = attrs.get("values") or []
        for v in values:
            mw_raw = v.get("value")
            ts_raw = v.get("datetime")
            if mw_raw is None or ts_raw is None:
                continue
            try:
                mw = float(mw_raw)
            except (TypeError, ValueError):
                continue

            if time_trunc == "day":
                # Broadcast the daily value across all 24 UTC hours of that day.
                try:
                    dt = datetime.fromisoformat(ts_raw)
                except ValueError:
                    continue
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                day_start = dt.astimezone(timezone.utc).replace(
                    hour=0, minute=0, second=0, microsecond=0
                )
                hours = [day_start + timedelta(hours=i) for i in range(24)]
                keys = [h.isoformat() for h in hours]
            else:
                hk = _parse_iso_to_utc_hour(ts_raw)
                if hk is None:
                    continue
                keys = [hk]

            for hk in keys:
                bucket = out[hk]
                if title in _WIND_TITLES:
                    bucket["wind"] += mw
                elif title in _SOLAR_TITLES:
                    bucket["solar"] += mw
                elif title in _NUCLEAR_TITLES:
                    bucket["nuclear"] += mw
                elif title in _FOSSIL_TITLES:
                    bucket["fossil"] += mw
                # Total includes every technology REE reports.
                bucket["total"] += mw
    return dict(out)


async def _fetch_with_fallback() -> dict[str, dict[str, float]]:
    """Try hourly granularity, fall back to daily; silent-skip on second fail."""
    now_utc = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    start = now_utc - timedelta(hours=_HISTORY_HOURS)
    end = now_utc + timedelta(hours=_FORECAST_HOURS)

    try:
        payload = await _fetch_one("hour", start, end)
        return _payload_to_hourly(payload, "hour")
    except Exception as exc:
        log.info("ree_spain hourly fetch failed (%s) — falling back to daily", exc)

    try:
        payload = await _fetch_one("day", start, end)
        return _payload_to_hourly(payload, "day")
    except Exception as exc:
        log.warning("ree_spain daily fallback also failed: %s", exc)
        return {}


async def _get_mix(time_trunc: str, date_key: str) -> dict[str, dict[str, float]]:
    return await cache.cached_fetch(
        f"ree:gen:peninsular:{time_trunc}:{date_key}",
        _TTL,
        _fetch_with_fallback,
    )


class REEAdapter:
    name = "ree_spain"

    def __init__(self, regions_map: dict[str, dict] | None = None) -> None:
        self.regions = regions_map or regions()

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        # Spain-only adapter.
        if not any(s.region == "ES" for s in slots):
            return slots

        # Cache key includes today's UTC date so the cache rolls naturally.
        date_key = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        try:
            mix = await _get_mix("hour", date_key)
        except Exception as exc:
            log.warning("ree_spain cached fetch failed: %s", exc)
            return slots

        if not mix:
            return slots

        for s in slots:
            if s.region != "ES":
                continue
            row = mix.get(_hour_key(s.start_time))
            if not row:
                continue
            # Only fill when ENTSO-E (or any prior adapter) hasn't already.
            if s.wind_mw == 0.0:
                s.wind_mw = row["wind"]
            if s.solar_mw == 0.0:
                s.solar_mw = row["solar"]
            if s.nuclear_mw == 0.0:
                s.nuclear_mw = row["nuclear"]
            if s.fossil_mw == 0.0:
                s.fossil_mw = row["fossil"]
            if s.total_generation_mw == 0.0:
                s.total_generation_mw = row["total"]
        return slots
