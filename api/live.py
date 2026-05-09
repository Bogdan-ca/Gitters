"""Live energy-map snapshot.

Builds one ``CandidateSlot`` per region for the current floor-hour, runs it
through every adapter, and returns a bundle of ``LiveRegionState`` objects.
Used by ``GET /live`` to render a real-time map of Europe.

A small in-memory TTL cache absorbs dashboard polling — multiple clients
hitting `/live` within ``_TTL_SECONDS`` get the same snapshot without
re-hammering the adapter pipeline. The adapter-level SQLite cache still
handles longer-horizon caching across processes.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

from api.adapters import all_adapters, regions
from api.contracts import CandidateSlot, LiveRegionState, LiveSnapshot

log = logging.getLogger("greenshift.live")

_TTL_SECONDS = 60
# Per-adapter wall-clock cap. Anything that hasn't returned by this point
# gets cancelled and the slot keeps whatever (default) values it had — the
# pipeline is built to tolerate missing fields, so a stuck adapter can't
# stall the whole /live response.
_PER_ADAPTER_TIMEOUT = 6.0
_LOCK = asyncio.Lock()
_CACHE: dict[str, tuple[float, LiveSnapshot]] = {}


def _renewable_share_pct(slot: CandidateSlot) -> float:
    """Wind+solar share of total generation, 0 when mix data is unavailable."""
    if slot.total_generation_mw <= 0:
        return 0.0
    pct = 100.0 * (slot.wind_mw + slot.solar_mw) / slot.total_generation_mw
    return max(0.0, min(100.0, pct))


def _to_region_state(slot: CandidateSlot, region_meta: dict) -> LiveRegionState:
    return LiveRegionState(
        region=slot.region,
        display_name=region_meta.get("display_name", slot.region),
        lat=float(region_meta["lat"]),
        lng=float(region_meta["lng"]),
        as_of=slot.start_time,
        intensity_g_per_kwh=slot.intensity_g_per_kwh,
        intensity_source=slot.intensity_source,
        fossil_pct=slot.fossil_pct,
        intensity_index=slot.gb_intensity_index or None,
        stale=slot.stale,
        day_ahead_price_eur_per_mwh=slot.day_ahead_price_eur_per_mwh,
        is_negative_price=slot.is_negative_price,
        is_low_price=slot.is_low_price,
        system_price_eur_per_mwh=slot.system_price_eur_per_mwh,
        wind_mw=slot.wind_mw,
        solar_mw=slot.solar_mw,
        nuclear_mw=slot.nuclear_mw,
        fossil_mw=slot.fossil_mw,
        total_generation_mw=slot.total_generation_mw,
        renewable_share_pct=_renewable_share_pct(slot),
        wind_speed_ms=slot.wind_speed_ms,
        cloud_cover_pct=slot.cloud_cover_pct,
        solar_ghi_w_m2=slot.solar_ghi_w_m2,
        weather_narrative=slot.weather_narrative,
        weather_source=slot.weather_source,
        spot_price_usd_per_hour=slot.spot_price_usd_per_hour,
        gpu_spot_price_usd_per_hour=slot.gpu_spot_price_usd_per_hour,
        gpu_provider=slot.gpu_provider,
        gpu_model=slot.gpu_model,
        hetzner_price_eur_per_hour=slot.hetzner_price_eur_per_hour,
        gcp_price_usd_per_hour=slot.gcp_price_usd_per_hour,
        subregion_intensity=dict(slot.subregion_intensity or {}),
    )


async def _hydrate_current_hour() -> LiveSnapshot:
    """Run every adapter against a one-slot-per-region grid and bundle the result.

    Adapters run concurrently (``asyncio.gather``) — most of the wall time is
    upstream HTTP I/O so serial execution was wasteful. Each adapter mutates
    the shared ``slots`` list in place; mutations are CPU-bound and run
    between awaits, so the GIL keeps individual field writes safe. When two
    adapters claim the same field for the same region (e.g. Elexon BMRS
    vs. Energy-Charts both writing GB price), the last writer wins — which
    used to be deterministic via list ordering and is now non-deterministic.
    Fine for a live-monitoring tile; if strict override semantics are ever
    needed, switch to per-adapter slot copies + a serial merge step.
    """
    region_map = regions()
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    slots = [CandidateSlot(region=code, start_time=now) for code in region_map]
    adapters = all_adapters()

    async def _run(adapter):
        try:
            await asyncio.wait_for(adapter.hydrate(slots), timeout=_PER_ADAPTER_TIMEOUT)
        except asyncio.TimeoutError:
            log.warning("live: adapter %s timed out after %.0fs", adapter.name, _PER_ADAPTER_TIMEOUT)
        except Exception as exc:
            log.warning("live: adapter %s failed: %s", adapter.name, exc)

    await asyncio.gather(*(_run(a) for a in adapters))

    states = [_to_region_state(s, region_map[s.region]) for s in slots]
    states.sort(key=lambda r: r.region)
    return LiveSnapshot(fetched_at=datetime.now(timezone.utc), regions=states)


async def snapshot() -> LiveSnapshot:
    """Cached current-hour snapshot. ``_TTL_SECONDS`` of staleness is fine
    for a dashboard tile — every adapter's own cache absorbs the rest.
    """
    key = "all"
    loop = asyncio.get_running_loop()
    now_ts = loop.time()
    cached = _CACHE.get(key)
    if cached and (now_ts - cached[0]) < _TTL_SECONDS:
        return cached[1]
    async with _LOCK:
        cached = _CACHE.get(key)
        if cached and (now_ts - cached[0]) < _TTL_SECONDS:
            return cached[1]
        fresh = await _hydrate_current_hour()
        _CACHE[key] = (loop.time(), fresh)
        return fresh


async def snapshot_one(region: str) -> LiveRegionState | None:
    """Single-region projection. Falls through to the bundled snapshot so the
    cache is shared — calling /live/DE and /live then /live/FR re-uses the
    same hydration pass.
    """
    bundle = await snapshot()
    for r in bundle.regions:
        if r.region == region:
            return r
    return None
