"""Ember Climate adapter — annual country-level grid carbon intensity.

Ember publishes an open yearly electricity dataset covering generation mix
and emissions intensity for ~200 countries. We pull the "Emissions intensity"
indicator (gCO2/kWh) for the latest available year per country and stamp it
on every slot in matching regions as ``country_grid_intensity_g_per_kwh``.

The value is *static annual context* — it does not change hour to hour and
is not used for scheduling decisions. The agent narrates it ("Poland's grid
averaged ~660 gCO2/kWh last year") and the sustainability snapshot surfaces
it next to the live hourly figure.

Live source (preferred, raw GitHub mirror):
  https://raw.githubusercontent.com/ember-climate/data-api-knowledge-base/main/yearly_full_release_long_format.csv
Fallback URL:
  https://ember-energy.org/app/uploads/2024/05/yearly_full_release_long_format.csv

License: CC-BY 4.0 (Ember Climate). No auth required.

Methodology: try GitHub raw → fall back to ember-energy.org → parse with the
stdlib ``csv`` module (no pandas), filter rows whose Variable mentions
"emissions intensity"/"co2 intensity" and whose Unit is gCO2/kWh, keep the
highest-year row per country. If anything fails, use the embedded
``_FALLBACK`` dict so the adapter still populates.

Cache TTL 604800s (1 week). Cache key: ``ember:annual_ci``.
"""
from __future__ import annotations

import csv
import io
import logging

from api.adapters import cache
from api.adapters.base import regions
from api.contracts import CandidateSlot

log = logging.getLogger("greenshift.adapter.ember")

_PRIMARY_URL = (
    "https://raw.githubusercontent.com/ember-climate/data-api-knowledge-base"
    "/main/yearly_full_release_long_format.csv"
)
_FALLBACK_URL = (
    "https://ember-energy.org/app/uploads/2024/05/"
    "yearly_full_release_long_format.csv"
)
_TTL = 604800  # 1 week — annual data
_CACHE_KEY = "ember:annual_ci"

# Region → ISO-2. Sub-national zones share the parent country's annual figure.
_REGION_TO_ISO2: dict[str, str] = {
    "DE": "DE", "DK1": "DK", "ES": "ES", "RO": "RO", "FR": "FR", "GB": "GB",
    "NL": "NL", "BE": "BE", "AT": "AT", "PT": "PT", "IT-NORD": "IT",
    "PL": "PL", "SE3": "SE", "FI": "FI", "NO2": "NO",
    "US-CAL": "US", "US-TEX": "US", "US-NY": "US", "US-MIDA": "US", "US-NW": "US",
}

# Ember's CSV is keyed by country name, not code; small whitelist of aliases.
_ISO2_TO_EMBER_NAMES: dict[str, tuple[str, ...]] = {
    "DE": ("Germany",),
    "DK": ("Denmark",),
    "ES": ("Spain",),
    "RO": ("Romania",),
    "FR": ("France",),
    "GB": ("United Kingdom", "UK"),
    "NL": ("Netherlands",),
    "BE": ("Belgium",),
    "AT": ("Austria",),
    "PT": ("Portugal",),
    "IT": ("Italy",),
    "PL": ("Poland",),
    "SE": ("Sweden",),
    "FI": ("Finland",),
    "NO": ("Norway",),
    "US": ("United States", "United States of America", "USA"),
}

# Embedded last-resort fallback (gCO2/kWh, latest published Ember figures).
_FALLBACK: dict[str, float] = {
    "DE": 380, "DK": 152, "ES": 158, "RO": 246, "FR": 56, "GB": 207, "NL": 268,
    "BE": 138, "AT": 110, "PT": 146, "IT": 280, "PL": 661, "SE": 41, "FI": 79,
    "NO": 32, "US": 367,
}


def _ember_name_to_iso2(name: str) -> str | None:
    n = name.strip().lower()
    for iso2, aliases in _ISO2_TO_EMBER_NAMES.items():
        for alias in aliases:
            if alias.lower() == n:
                return iso2
    return None


def _looks_like_intensity(variable: str, unit: str) -> bool:
    v = variable.lower()
    u = unit.lower()
    if "intensity" not in v:
        return False
    if not ("emissions" in v or "co2" in v or "co₂" in v):
        return False
    # Require gCO2/kWh-ish unit; reject mt or kg variants.
    return "gco2" in u.replace(" ", "").replace("/", "") or (
        "g" in u and "kwh" in u and "kg" not in u and "mt" not in u
    )


async def _download_csv() -> str | None:
    import httpx  # lazy

    for url in (_PRIMARY_URL, _FALLBACK_URL):
        try:
            async with httpx.AsyncClient(timeout=60, follow_redirects=True) as c:
                r = await c.get(url)
            if r.status_code == 200 and r.text:
                return r.text
            log.info("ember CSV %s returned %s", url, r.status_code)
        except Exception as exc:
            log.info("ember CSV %s failed: %s", url, exc)
    return None


def _parse_csv(text: str) -> dict[str, float]:
    """Return ``{iso2: gCO2/kWh}`` for the latest year per country."""
    reader = csv.DictReader(io.StringIO(text))
    if reader.fieldnames is None:
        return {}
    header_map = {h.lower().strip(): h for h in reader.fieldnames}

    def col(*candidates: str) -> str | None:
        for c in candidates:
            if c in header_map:
                return header_map[c]
        return None

    area_col = col("area", "country", "country name", "entity")
    var_col = col("variable", "indicator")
    unit_col = col("unit")
    year_col = col("year")
    val_col = col("value", "intensity", "emissions intensity")
    if not (area_col and var_col and unit_col and year_col and val_col):
        log.warning("ember CSV missing expected columns: %s", reader.fieldnames)
        return {}

    best: dict[str, tuple[int, float]] = {}
    for row in reader:
        try:
            if not _looks_like_intensity(row.get(var_col, "") or "", row.get(unit_col, "") or ""):
                continue
            iso2 = _ember_name_to_iso2(row.get(area_col, "") or "")
            if iso2 is None:
                continue
            year_raw = row.get(year_col)
            val_raw = row.get(val_col)
            if year_raw is None or val_raw in (None, ""):
                continue
            year = int(float(year_raw))
            val = float(val_raw)
        except (ValueError, TypeError):
            continue
        cur = best.get(iso2)
        if cur is None or year > cur[0]:
            best[iso2] = (year, val)

    return {iso2: v for iso2, (_, v) in best.items()}


async def _load_intensity_map() -> dict[str, float]:
    """Live CSV when reachable, embedded fallback otherwise."""
    text = await _download_csv()
    if text:
        try:
            parsed = _parse_csv(text)
            if parsed:
                # Backfill any ISO-2 the live CSV missed from the embedded
                # fallback, so all known regions still populate.
                merged: dict[str, float] = dict(_FALLBACK)
                merged.update(parsed)
                return merged
            log.warning("ember CSV parsed empty, using embedded fallback")
        except Exception as exc:
            log.warning("ember CSV parse failed (%s), using embedded fallback", exc)
    return dict(_FALLBACK)


async def _get_intensity_map() -> dict[str, float]:
    return await cache.cached_fetch(_CACHE_KEY, _TTL, _load_intensity_map)


class EmberClimateAdapter:
    name = "ember"

    def __init__(self, regions_map: dict[str, dict] | None = None) -> None:
        self.regions = regions_map or regions()

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        try:
            ci_by_iso2: dict[str, float] = await _get_intensity_map()
        except Exception as exc:
            log.warning("ember intensity map unavailable (%s); using fallback", exc)
            ci_by_iso2 = dict(_FALLBACK)

        for s in slots:
            iso2 = _REGION_TO_ISO2.get(s.region)
            if iso2 is None:
                continue
            value = ci_by_iso2.get(iso2)
            if value is None:
                continue
            try:
                s.country_grid_intensity_g_per_kwh = float(value)
            except (ValueError, TypeError):
                continue
        return slots
