"""Sustainability projection.

Builds one ``CandidateSlot`` per region for the current floor-hour, runs it
through every adapter, and projects the sustainability-relevant fields into
``SustainabilityRegionState`` objects for ``GET /sustainability``.

Aggregates ~40 government, agency, NGO and operator data sources covering:
  * Carbon — live grid intensity (Electricity Maps, NESO, Energinet, ENTSO-E,
    EIA, eGRID, Climate TRACE) plus country annual fallbacks (Ember Climate,
    World Bank, GHG Protocol).
  * Water — WRI Aqueduct stress, JRC EDO + US Drought Monitor, USGS streamflow.
  * Air quality — OpenAQ.
  * Community — EPA EJScreen percentile.
  * E-waste — Eurostat env_waselee + UN Global E-waste Monitor.
  * Embodied — Boavizta reference server.
  * Operator + regulatory badges — RE100, SBTi, 24/7 CFE, CNDCP, EU CoC,
    EU 2024/1364, EnEfG, IFRS S2, CA SB 253/261, EPA GHGRP and others.

Two cache tiers:
  * In-memory TTL (60 s) — absorbs dashboard polling within a single process.
  * DB-backed snapshot (1 h) in greenshift.db — survives container restarts
    so cold boots on HF Spaces / similar return instantly from the last
    known-good snapshot while a refresh kicks off in the background.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import time
from datetime import datetime, timezone

from api.adapters import all_adapters, regions
from api.contracts import (
    CandidateSlot,
    SustainabilityRegionState,
    SustainabilitySnapshot,
)

log = logging.getLogger("greenshift.sustainability")

_TTL_SECONDS = 60
_DB_TTL_SECONDS = 3600  # 1 h — outlast container restarts
_LOCK = asyncio.Lock()
_CACHE: dict[str, tuple[float, SustainabilitySnapshot]] = {}
_DB_CACHE_KEY = "sustainability::snapshot"

# Per-adapter and total-hydration deadlines. With the gather() fan-out
# below, total wallclock is roughly ``max(adapter_time)``. The per-adapter
# timeout caps any single stalling upstream; the total budget is the
# safety net that triggers the stale-DB fallback if something on the host
# (GIL contention, DNS storm) blows past it.
_PER_ADAPTER_TIMEOUT = float(os.getenv("GREENSHIFT_SUSTAIN_PER_ADAPTER_S", "4.0"))
_TOTAL_BUDGET_S = float(os.getenv("GREENSHIFT_SUSTAIN_BUDGET_S", "15.0"))


def _db_path() -> str:
    return os.getenv("GREENSHIFT_DB", "greenshift.db")


def _db_load_snapshot(*, allow_stale: bool = False) -> SustainabilitySnapshot | None:
    """Read the last persisted snapshot from greenshift.db, or None if missing
    / can't be parsed.

    With ``allow_stale=False`` (default), entries older than
    ``_DB_TTL_SECONDS`` are treated as misses. With ``allow_stale=True`` we
    return the row regardless of age — callers that just hit the hydration
    budget would rather paint stale-but-real data than 504.
    """
    try:
        conn = sqlite3.connect(_db_path())
        try:
            row = conn.execute(
                "SELECT value, stored_at FROM cache WHERE key = ?",
                (_DB_CACHE_KEY,),
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        log.warning("sustainability: db cache read failed: %s", exc)
        return None
    if row is None:
        return None
    value, stored_at = row
    if not allow_stale and (time.time() - float(stored_at)) > _DB_TTL_SECONDS:
        return None
    try:
        return SustainabilitySnapshot.model_validate_json(value)
    except (ValueError, TypeError) as exc:
        log.warning("sustainability: db cache parse failed: %s", exc)
        return None


def _db_save_snapshot(snap: SustainabilitySnapshot) -> None:
    """Persist ``snap`` to greenshift.db. Best-effort — failures don't break
    the request, only forfeit cross-restart caching for this snapshot."""
    try:
        payload = snap.model_dump_json()
        conn = sqlite3.connect(_db_path())
        try:
            conn.execute(
                "INSERT INTO cache(key, value, stored_at) VALUES(?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
                "stored_at=excluded.stored_at",
                (_DB_CACHE_KEY, payload, time.time()),
            )
            conn.commit()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        log.warning("sustainability: db cache write failed: %s", exc)


_METHODOLOGY = [
    "Carbon: live grid intensity per ISO 30134-8 CER definition; "
    "GHG Protocol Scope 2 dual reporting (location + market-based fallback).",
    "Water: WRI Aqueduct 4.0 BWS score + ISO 14046 footprint references.",
    "Embodied carbon: Boavizta LCA per ITU-T L.1410, amortized per ISO 30134.",
    "Operator badges: RE100, SBTi, 24/7 CFE Compact, Climate Neutral Data "
    "Centre Pact, EU Code of Conduct for Energy Efficiency in DCs.",
    "Regulatory: EU Reg 2024/1364 (Data Centre Rating Scheme), Germany EnEfG, "
    "IFRS S2, US EPA GHGRP, California SB 253/261.",
]

_SOURCES = [
    "Electricity Maps (electricitymaps.com)",
    "NESO UK Carbon Intensity API (carbonintensity.org.uk) — CC-BY 4.0",
    "Energinet Energi Data Service (energidataservice.dk) — CC-BY 4.0",
    "ENTSO-E Transparency Platform (entsoe.eu)",
    "EIA Open Data API v2 (eia.gov/opendata)",
    "EPA eGRID2022 (epa.gov/egrid) — public domain",
    "ERCOT public dashboard (ercot.com)",
    "Elia Open Data (opendata.elia.be) — CC-BY 2.0",
    "Climate TRACE v6 (climatetrace.org) — CC-BY 4.0",
    "Ember Climate (ember-energy.org) — CC-BY 4.0",
    "World Bank Open Data — CC-BY 4.0",
    "WRI/WBCSD GHG Protocol grid emission factors",
    "WRI Aqueduct 4.0 (wri.org/aqueduct) — CC-BY 4.0",
    "US Drought Monitor (NDMC at UNL)",
    "JRC European Drought Observatory (edo.jrc.ec.europa.eu)",
    "USGS NWIS (waterservices.usgs.gov) — public domain",
    "OpenAQ v3 (openaq.org) — CC-BY 4.0",
    "EPA EJScreen 2.3 (ejscreen.epa.gov) — public domain",
    "Eurostat env_waselee (ec.europa.eu/eurostat) — CC-BY 4.0",
    "UN Global E-waste Monitor 2024 (UNITAR/ITU)",
    "Boavizta API (api.boavizta.org) — CC-BY-SA",
    "RE100 (there100.org), SBTi (sciencebasedtargets.org)",
    "Climate Neutral Data Centre Pact (climateneutraldatacentre.net)",
    "EU Code of Conduct for DCs (e3p.jrc.ec.europa.eu)",
    "Open-Meteo (open-meteo.com) — CC-BY 4.0",
    "NASA POWER (power.larc.nasa.gov) — public domain",
]


def _renewable_share_pct(slot: CandidateSlot) -> float:
    if slot.total_generation_mw <= 0:
        return 0.0
    pct = 100.0 * (slot.wind_mw + slot.solar_mw) / slot.total_generation_mw
    return max(0.0, min(100.0, pct))


def _attributions_for(slot: CandidateSlot) -> list[str]:
    """Cite only the upstreams that actually contributed a value to this slot."""
    attrib: list[str] = []
    if slot.intensity_source:
        attrib.append(f"grid_intensity:{slot.intensity_source}")
    if slot.grid_intensity_annual_source:
        attrib.append(f"grid_intensity_annual:{slot.grid_intensity_annual_source}")
    if slot.air_quality_source:
        attrib.append(f"air_quality:{slot.air_quality_source}")
    if slot.embodied_source:
        attrib.append(f"embodied:{slot.embodied_source}")
    if slot.country_renewable_share_pct is not None:
        attrib.append("country_renewable_share:world_bank")
    if slot.country_grid_intensity_g_per_kwh is not None:
        attrib.append("country_grid_intensity:ember")
    if slot.water_stress_label:
        attrib.append("water_stress:wri_aqueduct")
    if slot.drought_status:
        if slot.region.startswith("US-"):
            attrib.append("drought:us_drought_monitor")
        else:
            attrib.append("drought:jrc_edo")
    if slot.streamflow_anomaly_pct is not None:
        attrib.append("streamflow:usgs_nwis")
    if slot.community_burden_percentile is not None:
        attrib.append("community:epa_ejscreen")
    if slot.ewaste_recycling_pct is not None:
        if slot.region.startswith("US-"):
            attrib.append("ewaste:un_global_ewaste_monitor")
        else:
            attrib.append("ewaste:eurostat_env_waselee")
    if slot.regional_emissions_inventory_mt is not None:
        attrib.append("national_inventory:climate_trace")
    return attrib


def _to_region_state(slot: CandidateSlot, region_meta: dict) -> SustainabilityRegionState:
    return SustainabilityRegionState(
        region=slot.region,
        display_name=region_meta.get("display_name", slot.region),
        lat=float(region_meta["lat"]),
        lng=float(region_meta["lng"]),
        as_of=slot.start_time,
        # Carbon / electricity
        grid_intensity_g_per_kwh=slot.intensity_g_per_kwh,
        grid_intensity_source=slot.intensity_source,
        grid_intensity_annual_g_per_kwh=slot.grid_intensity_annual_g_per_kwh,
        grid_intensity_annual_source=slot.grid_intensity_annual_source,
        fossil_pct=slot.fossil_pct,
        renewable_share_pct=_renewable_share_pct(slot),
        country_renewable_share_pct=slot.country_renewable_share_pct,
        country_grid_intensity_g_per_kwh=slot.country_grid_intensity_g_per_kwh,
        regional_emissions_inventory_mt=slot.regional_emissions_inventory_mt,
        # Water
        water_stress_score=slot.water_stress_score,
        water_stress_label=slot.water_stress_label,
        drought_status=slot.drought_status,
        streamflow_anomaly_pct=slot.streamflow_anomaly_pct,
        # Air quality
        air_quality_pm25_ug_m3=slot.air_quality_pm25_ug_m3,
        air_quality_no2_ug_m3=slot.air_quality_no2_ug_m3,
        air_quality_aqi=slot.air_quality_aqi,
        air_quality_source=slot.air_quality_source,
        # Community
        community_burden_percentile=slot.community_burden_percentile,
        # E-waste
        ewaste_recycling_pct=slot.ewaste_recycling_pct,
        ewaste_kg_per_capita=slot.ewaste_kg_per_capita,
        # Embodied
        embodied_kgco2e_reference_server=slot.embodied_kgco2e_reference_server,
        embodied_source=slot.embodied_source,
        # Badges
        operator_targets=list(slot.operator_targets),
        regulatory_disclosures=list(slot.regulatory_disclosures),
        eu_coc_participant=slot.eu_coc_participant,
        cndcp_signatory=slot.cndcp_signatory,
        attributions=_attributions_for(slot),
    )


async def _hydrate_current_hour() -> SustainabilitySnapshot:
    """Run every adapter against a one-slot-per-region grid and bundle the result.

    Adapters run concurrently (``asyncio.gather``) — almost all the wall time
    is upstream HTTP I/O, so the previous serial loop summed to 60–150s on
    HF Spaces' slow egress. With the gather, total time is roughly
    ``max(adapter_time)`` — typically single-digit seconds. Mirrors the
    pattern in ``api.live._hydrate_current_hour``.

    Each adapter mutates the shared ``slots`` list in place; mutations are
    CPU-bound and run between awaits, so the GIL keeps individual field
    writes safe. When two adapters claim the same field for the same region
    (e.g. ElectricityMaps vs UK NESO), last-writer wins. Determinism trades
    away here for speed — fine for a live-snapshot tile.
    """
    region_map = regions()
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    slots = [CandidateSlot(region=code, start_time=now) for code in region_map]
    adapters = all_adapters()

    async def _run(adapter):
        try:
            await asyncio.wait_for(
                adapter.hydrate(slots), timeout=_PER_ADAPTER_TIMEOUT
            )
        except asyncio.TimeoutError:
            log.info(
                "sustainability: adapter %s timed out after %.1fs",
                adapter.name, _PER_ADAPTER_TIMEOUT,
            )
        except Exception as exc:
            log.warning("sustainability: adapter %s failed: %s", adapter.name, exc)

    await asyncio.gather(*(_run(a) for a in adapters))

    states = [_to_region_state(s, region_map[s.region]) for s in slots]
    states.sort(key=lambda r: r.region)
    return SustainabilitySnapshot(
        fetched_at=datetime.now(timezone.utc),
        regions=states,
        methodology=list(_METHODOLOGY),
        sources=list(_SOURCES),
    )


async def snapshot() -> SustainabilitySnapshot:
    """Cached current-hour sustainability snapshot.

    Cache lookup order: in-memory TTL → fresh DB-persisted snapshot (within
    ``_DB_TTL_SECONDS``) → fresh adapter hydration (bounded by the total
    budget) → stale DB-persisted snapshot. The stale tier exists so a slow
    cold start on HF Spaces still paints a real response within the
    dashboard's request timeout.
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
        # Fresh DB hit (within 1h TTL) — usually instant.
        db_snap = _db_load_snapshot()
        if db_snap is not None:
            _CACHE[key] = (loop.time(), db_snap)
            return db_snap
        # No fresh cache. Hydrate, but cap the total wallclock so a slow
        # upstream can't stall the dashboard request past its own timeout.
        try:
            fresh = await asyncio.wait_for(
                _hydrate_current_hour(),
                timeout=_TOTAL_BUDGET_S,
            )
        except asyncio.TimeoutError:
            log.warning(
                "sustainability: hydration exceeded %.0fs budget, falling back to stale DB snapshot",
                _TOTAL_BUDGET_S,
            )
            stale = _db_load_snapshot(allow_stale=True)
            if stale is not None:
                _CACHE[key] = (loop.time(), stale)
                return stale
            raise
        _CACHE[key] = (loop.time(), fresh)
        _db_save_snapshot(fresh)
        return fresh


async def snapshot_one(region: str) -> SustainabilityRegionState | None:
    bundle = await snapshot()
    for r in bundle.regions:
        if r.region == region:
            return r
    return None
