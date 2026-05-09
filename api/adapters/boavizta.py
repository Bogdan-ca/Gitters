"""Boavizta server LCA adapter — embodied-carbon reference for one server.

Boavizta is an open-source environmental-impact assessment project. Their
public API exposes a server LCA (life-cycle assessment) endpoint that
returns the GWP "embedded" impact (manufacturing + transport + end-of-life)
for an arbitrary server configuration. We post a single, representative
dual-socket rack server (Dell-R740-class: 2x 24-core CPUs, 12x 32GB RAM,
2x 1TB SSD, 4-year service life) and stamp the resulting kgCO2e onto every
slot as ``embodied_kgco2e_reference_server``.

The number is region-independent — embodied carbon lives in the hardware,
not the grid — so the same value is broadcast to every slot regardless of
its ``region``. The agent uses it to narrate "operational savings versus
the ~1.2 t CO2e baked into a typical rack server".

Endpoint:
  POST https://api.boavizta.org/v1/server/?verbose=false

License: code is AGPL, the impact-factor data is CC-BY-SA 4.0. We cite
Boavizta in the methodology block of ``GET /sustainability``.

Method: single fixed POST body, response shape
``impacts.gwp.embedded.value`` in kg CO2eq. We tolerate the ``g`` unit if
Boavizta ever changes the default and convert to kg.

Cache TTL 86400s (the LCA database refreshes far less often than daily, so
once-per-day is conservative). Cache key: ``boavizta:reference_rack``.
"""
from __future__ import annotations

import logging
from typing import Any

from api.contracts import CandidateSlot

log = logging.getLogger("greenshift.adapter.boavizta")

_BOAVIZTA_URL = "https://api.boavizta.org/v1/server/?verbose=false"
_TTL = 86400  # 24h — embodied-carbon factors are essentially static.
_CACHE_KEY = "boavizta:reference_rack"

# Representative dual-socket rack server (Dell R740-class). 4-year service
# life expressed in hours (4 * 365 * 24 = 35040). Boavizta amortises
# end-of-life impacts over this lifetime when computing ``embedded``.
_REFERENCE_BODY: dict[str, Any] = {
    "model": {"type": "rack"},
    "configuration": {
        "cpu": {"units": 2, "core_units": 24},
        "ram": [{"units": 12, "capacity": 32}],
        "disk": [{"units": 2, "type": "ssd", "capacity": 1000}],
    },
    "usage": {"hours_life_time": 35040},
}


async def _fetch_reference_kgco2e() -> float | None:
    """POST the reference-server body and pull GWP embedded value in kg.

    Returns None on any unexpected payload shape so the caller can
    silent-skip without poisoning the slot.
    """
    import httpx  # lazy

    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.post(_BOAVIZTA_URL, json=_REFERENCE_BODY)
    r.raise_for_status()
    payload: Any = r.json()

    if not isinstance(payload, dict):
        log.warning("boavizta unexpected payload type: %s", type(payload))
        return None

    impacts = payload.get("impacts")
    if not isinstance(impacts, dict):
        log.warning("boavizta payload missing impacts block")
        return None

    gwp = impacts.get("gwp")
    if not isinstance(gwp, dict):
        log.warning("boavizta payload missing impacts.gwp block")
        return None

    embedded = gwp.get("embedded")
    if not isinstance(embedded, dict):
        log.warning("boavizta payload missing impacts.gwp.embedded block")
        return None

    value = embedded.get("value")
    if not isinstance(value, (int, float)):
        log.warning("boavizta embedded.value not numeric: %r", value)
        return None

    # Boavizta defaults to kg CO2eq, but the response also tags the unit.
    # If it ever changes to grams, normalise to kg here.
    unit = str(embedded.get("unit", "kgCO2eq")).lower()
    if unit.startswith("g") and not unit.startswith("kg"):
        value = float(value) / 1000.0

    return float(value)


async def _get_reference_kgco2e() -> float | None:
    from api.adapters import cache  # lazy

    return await cache.cached_fetch(
        _CACHE_KEY, _TTL, _fetch_reference_kgco2e,
    )


class BoaviztaAdapter:
    name = "boavizta"

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        if not slots:
            return slots
        try:
            kg = await _get_reference_kgco2e()
        except Exception as exc:
            log.warning("boavizta fetch failed: %s", exc)
            return slots

        if kg is None:
            return slots

        # Region-independent: stamp every slot with the same reference value.
        for s in slots:
            s.embodied_kgco2e_reference_server = kg
            s.embodied_source = "boavizta"
        return slots
