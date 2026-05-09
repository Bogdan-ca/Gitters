"""ElectricityMaps adapter.

Two operations: current intensity for a zone, 24-hour forecast for a zone.
Every call goes through the cache (ttl=3600). The pre-warm script populates
the cache before the demo.

TODO: implement live HTTP fetcher. Stub returns deterministic mock data so
downstream modules (orchestrator, optimizer) can be developed in parallel.
"""
from __future__ import annotations

import os
from typing import Any

from api.adapters import cache

_BASE_URL = "https://api.electricitymap.org/v3"
_TTL = 3600  # 1 hour


def _token() -> str | None:
    return os.getenv("ELECTRICITYMAPS_TOKEN")


async def latest(zone: str) -> dict[str, Any]:
    """Return ``{carbonIntensity, fossilFuelPercentage}`` for ``zone``."""

    async def _fetch() -> dict[str, Any]:
        # TODO: real httpx call to /carbon-intensity/latest?zone=...
        # Headers: {"auth-token": _token()}
        return {"carbonIntensity": 350.0, "fossilFuelPercentage": 40.0, "zone": zone}

    return await cache.cached_fetch(f"emaps:latest:{zone}", _TTL, _fetch)


async def forecast(zone: str) -> list[dict[str, Any]]:
    """Return 24h forecast list of ``{datetime, carbonIntensity, ...}``."""

    async def _fetch() -> list[dict[str, Any]]:
        # TODO: real httpx call to /carbon-intensity/forecast?zone=...
        return []

    return await cache.cached_fetch(f"emaps:forecast:{zone}", _TTL, _fetch)
