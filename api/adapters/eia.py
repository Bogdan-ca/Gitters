"""EIA v2 adapter — US grid context (spec §4.x).

The current ``regions.json`` ships only European zones (DE, DK1, ES, RO, FR,
GB) so this adapter is wired in as *forward-looking context only*: no slots
are mutated unless a US region is added later (``region == 'US'`` or
similar). Currently the adapter just no-ops gracefully — it's wired in so
adding a US region requires no orchestrator changes.

When ``EIA_API_KEY`` is set, ``hydrate()`` will still fetch and cache the
latest US48 demand value to confirm the wiring works (logged at INFO), but
no ``CandidateSlot`` field is mutated. If the env var is unset, the adapter
silent-skips entirely.

Endpoint:
  GET https://api.eia.gov/v2/electricity/rto/region-data/data/
      ?api_key={key}&frequency=hourly&data[0]=value
      &facets[respondent][]=US48&start={iso_hour}
      &sort[0][column]=period&sort[0][direction]=desc&offset=0&length=1

Cache TTL 1800s, key ``eia:us48:demand``.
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

log = logging.getLogger("greenshift.adapter.eia")

EIA_BASE = "https://api.eia.gov/v2/electricity/rto/region-data/data/"
_TTL = 1800
_CACHE_KEY = "eia:us48:demand"
# Tokens that, if a slot's ``region`` ever matches one, the adapter would
# treat as a US zone. Today none exist in regions.json so the membership
# test is always False and the loop is a deliberate no-op.
_US_REGION_TOKENS = {"US", "US48", "US-CONTIGUOUS"}


def _api_key() -> str | None:
    return os.getenv("EIA_API_KEY")


async def _fetch_us48_demand() -> dict[str, Any] | None:
    """Fetch the most recent US48 hourly demand record.

    Returns the raw record dict (``period``, ``value``, ``respondent`` etc.)
    or None on any non-success response shape. Never raises — caller wraps
    this in ``cached_fetch`` and we want the cache to store None gracefully
    if upstream is broken.
    """
    key = _api_key()
    if not key:
        return None
    start_iso = round_hour(datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H")
    params = {
        "api_key": key,
        "frequency": "hourly",
        "data[0]": "value",
        "facets[respondent][]": "US48",
        "start": start_iso,
        "sort[0][column]": "period",
        "sort[0][direction]": "desc",
        "offset": "0",
        "length": "1",
    }
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.get(EIA_BASE, params=params)
    r.raise_for_status()
    payload = r.json()
    data = (payload.get("response") or {}).get("data") or []
    if not data:
        return None
    return data[0]


async def _get_us48_demand() -> dict[str, Any] | None:
    return await cache.cached_fetch(
        _CACHE_KEY, _TTL, _fetch_us48_demand,
    )


class EIAAdapter:
    name = "eia"

    def __init__(self, regions_map: dict[str, dict] | None = None) -> None:
        self.regions = regions_map or regions()

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        # Confirm the wiring works when an API key is configured. We do not
        # mutate any slot — this is purely forward-looking context. Once a
        # US region is added to regions.json, the loop below will start
        # populating fields without orchestrator changes.
        if _api_key():
            try:
                record = await _get_us48_demand()
                if record is not None:
                    log.info(
                        "eia US48 latest demand period=%s value=%s",
                        record.get("period"), record.get("value"),
                    )
            except Exception as exc:
                log.warning("eia US48 demand fetch failed: %s", exc)

        # No-op slot pass: today no slot has a US region so this loop never
        # mutates anything. Kept explicit so the orchestrator wiring is the
        # only change needed when a US zone is introduced.
        for s in slots:
            if s.region not in _US_REGION_TOKENS:
                continue
            # Reserved: when a US region exists we'd map demand → a context
            # field here. Today this branch is unreachable.
            continue
        return slots
