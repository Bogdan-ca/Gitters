"""Adapter protocol and the shared regions registry (integration spec §2/§3).

Every data-source adapter implements ``Adapter.hydrate(slots)``: it mutates
the slots in place, populating only the fields it owns, and returns the same
list. Adapters never talk to each other; the optimizer never knows there are
six sources.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Protocol

from api.contracts import CandidateSlot

REGIONS_JSON_PATH = Path(__file__).resolve().parents[2] / "regions.json"


class Adapter(Protocol):
    name: str

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        ...


_REGIONS_CACHE: dict[str, dict] | None = None


def regions() -> dict[str, dict]:
    """Load the spec-§1 regions.json mapping. Cached per process."""
    global _REGIONS_CACHE
    if _REGIONS_CACHE is None:
        _REGIONS_CACHE = json.loads(REGIONS_JSON_PATH.read_text())
    return _REGIONS_CACHE


def round_hour(dt):
    """Floor a datetime to the hour (UTC-naive comparison-safe)."""
    return dt.replace(minute=0, second=0, microsecond=0)
