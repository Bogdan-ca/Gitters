"""RTE éCO2mix adapter via ODRE (French TSO official open data).

API:        https://odre.opendatasoft.com/api/explore/v2.1/catalog/datasets/
                eco2mix-national-tr/records
Owner:      RTE — Réseau de Transport d'Électricité, the French state-owned
            transmission system operator. Data is published through ODRE
            (Open Data Réseaux Énergies) on the opendatasoft platform under
            CC-BY 2.0.
Auth:       None. Public, unauthenticated.
Fields populated (only when ``region == "FR"`` and the existing value is 0):
    - ``intensity_g_per_kwh``    — RTE's official ``taux_co2`` (g CO2 / kWh).
    - ``intensity_source``       — ``"rte_eco2mix"`` whenever set.
    - ``wind_mw``                — ``eolien`` (or eolien_terrestre+offshore).
    - ``solar_mw``               — ``solaire``.
    - ``nuclear_mw``             — ``nucleaire``.
    - ``fossil_mw``              — ``fioul + charbon + gaz``.
    - ``total_generation_mw``    — sum of the above + hydraulique + bioenergies
                                   + pompage.

The éCO2mix-national-tr dataset is the official near-real-time French
generation mix, refreshed every 15 minutes. We grab the latest 200 records
(~50 hours of coverage) and bucket to the hour by taking the on-the-hour
sample only — that matches how ENTSO-E and ElectricityMaps publish hourly
slots and avoids the noisy 15-min curtailment dips.

This adapter SUPERSEDES the ENTSO-E generation feed for FR when both run:
RTE owns the truth for French generation, and the priority order in
``orchestrator.py`` runs ENTSO-E first and RTE after, so RTE wins on
conflict. We only overwrite slot fields that are still at the zero default,
so a subregional override (e.g. SMARD for DE) is never clobbered.

Failure mode: silent skip. Logs and leaves slot fields untouched.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from api.adapters import cache
from api.adapters.base import regions
from api.contracts import CandidateSlot

log = logging.getLogger("greenshift.adapter.rte_france")

ODRE_BASE = (
    "https://odre.opendatasoft.com/api/explore/v2.1/catalog/datasets/"
    "eco2mix-national-tr/records"
)
_TTL = 900  # 15 minutes — matches the ODRE refresh cadence.
_PAGE = 100  # ODRE caps ``limit`` at 100; we paginate.
_PAGES = 2   # 200 records ≈ 2 days at 15-min resolution.


def _hour_key(dt: datetime) -> str:
    base = dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return base.replace(minute=0, second=0, microsecond=0).isoformat()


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


def _num(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


async def _fetch_national() -> dict[str, dict[str, Any]]:
    """Return ``{hour_iso_utc: row}`` for on-the-hour entries only.

    ODRE caps ``limit`` at 100 records per call so we paginate with
    ``offset`` to cover ~2 days of 15-min samples.
    """
    cutoff = (datetime.now(timezone.utc) - timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%S")
    by_hour: dict[str, dict[str, Any]] = {}
    async with httpx.AsyncClient(timeout=30) as c:
        for page in range(_PAGES):
            params = {
                "order_by": "date_heure desc",
                "where": f"date_heure >= '{cutoff}'",
                "limit": str(_PAGE),
                "offset": str(page * _PAGE),
            }
            r = await c.get(ODRE_BASE, params=params)
            r.raise_for_status()
            payload: dict[str, Any] = r.json()
            rows: list[dict[str, Any]] = payload.get("results", []) or []
            if not rows:
                break
            for row in rows:
                dt = _parse_iso(row.get("date_heure", ""))
                if dt is None:
                    continue
                # On-the-hour entries only — éCO2mix posts at :00/:15/:30/:45.
                if dt.minute != 0 or dt.second != 0:
                    continue
                hk = _hour_key(dt)
                # Keep the first (newest) row we see per hour.
                by_hour.setdefault(hk, row)
    return by_hour


async def _get_national() -> dict[str, dict[str, Any]]:
    return await cache.cached_fetch("rte_eco2mix:national", _TTL, _fetch_national)


def _wind_mw(row: dict[str, Any]) -> float | None:
    eol = _num(row.get("eolien"))
    if eol is not None:
        return eol
    onshore = _num(row.get("eolien_terrestre"))
    offshore = _num(row.get("eolien_offshore"))
    if onshore is None and offshore is None:
        return None
    return (onshore or 0.0) + (offshore or 0.0)


def _fossil_mw(row: dict[str, Any]) -> float | None:
    fioul = _num(row.get("fioul"))
    charbon = _num(row.get("charbon"))
    gaz = _num(row.get("gaz"))
    if fioul is None and charbon is None and gaz is None:
        return None
    return (fioul or 0.0) + (charbon or 0.0) + (gaz or 0.0)


class RTEFranceAdapter:
    name = "rte_eco2mix"

    def __init__(self, regions_map: dict[str, dict] | None = None) -> None:
        self.regions = regions_map or regions()

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        needs_fr = any(s.region == "FR" for s in slots)
        if not needs_fr:
            return slots
        try:
            by_hour = await _get_national()
        except Exception as exc:
            log.warning("rte_eco2mix fetch failed: %s", exc)
            return slots

        fetched_at = datetime.now(timezone.utc)
        for s in slots:
            if s.region != "FR":
                continue
            row = by_hour.get(_hour_key(s.start_time))
            if not row:
                continue

            taux = _num(row.get("taux_co2"))
            if taux is not None:
                s.intensity_g_per_kwh = taux
                s.intensity_source = "rte_eco2mix"
                s.fetched_at = fetched_at

            wind = _wind_mw(row)
            if wind is not None and s.wind_mw == 0.0:
                s.wind_mw = wind

            solar = _num(row.get("solaire"))
            if solar is not None and s.solar_mw == 0.0:
                s.solar_mw = solar

            nuclear = _num(row.get("nucleaire"))
            if nuclear is not None and s.nuclear_mw == 0.0:
                s.nuclear_mw = nuclear

            fossil = _fossil_mw(row)
            if fossil is not None and s.fossil_mw == 0.0:
                s.fossil_mw = fossil

            if s.total_generation_mw == 0.0:
                hydraulique = _num(row.get("hydraulique")) or 0.0
                bioenergies = _num(row.get("bioenergies")) or 0.0
                pompage = _num(row.get("pompage")) or 0.0
                total = (
                    (wind or 0.0)
                    + (solar or 0.0)
                    + (nuclear or 0.0)
                    + (fossil or 0.0)
                    + hydraulique
                    + bioenergies
                    + pompage
                )
                if total > 0:
                    s.total_generation_mw = total
                if not s.fetched_at:
                    s.fetched_at = fetched_at
        return slots
