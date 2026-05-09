"""ENTSO-E curtailment adapter.

Returns estimated curtailed MWh for a (zone, hour). ENTSO-E doesn't publish
curtailment directly for all zones; the heuristic is high renewable
generation combined with day-ahead prices at or below zero.

Failure mode: on any error, return 0.0 — the optimizer behaves as if no
curtailment is happening, which is conservative (savings understated, never
overstated).
"""
from __future__ import annotations

import os
from datetime import datetime

from api.adapters import cache

_TTL = 3600


def _token() -> str | None:
    return os.getenv("ENTSOE_TOKEN")


async def curtailed_mwh(zone: str, when: datetime) -> float:
    """Estimated curtailed MWh for (zone, hour). Returns 0.0 if unknown."""
    key = f"entsoe:curtail:{zone}:{when.strftime('%Y%m%d%H')}"

    async def _fetch() -> float:
        # TODO: use entsoe-py:
        #   from entsoe import EntsoePandasClient
        #   client = EntsoePandasClient(api_key=_token())
        #   gen   = client.query_generation(zone, start, end, psr_type=...)
        #   price = client.query_day_ahead_prices(zone, start, end)
        # Heuristic: high wind+solar AND price <= 0 -> curtailment present.
        return 0.0

    try:
        return float(await cache.cached_fetch(key, _TTL, _fetch))
    except Exception:
        return 0.0
