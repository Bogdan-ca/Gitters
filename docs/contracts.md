# Contracts — Data Model Reference

[`api/contracts.py`](../api/contracts.py) defines every type that
crosses a module boundary in GreenShift. The Pydantic types cross the
HTTP boundary; the dataclasses (`CandidateSlot`, `CandidateResult`) are
internal and never reach the API.

This doc is the field-by-field reference. For the wire-level API
shape see [`api.md`](./api.md); for what each adapter writes onto
`CandidateSlot`, see [`adapters.md`](./adapters.md).

---

## Table of contents

- [API-boundary types](#api-boundary-types)
  - [Compute](#compute)
  - [JobManifest](#jobmanifest)
  - [CarbonComponents](#carboncomponents)
  - [RejectedAlternative](#rejectedalternative)
  - [Decision](#decision)
  - [BudgetStatus](#budgetstatus)
  - [LiveRegionState](#liveregionstate)
  - [LiveSnapshot](#livesnapshot)
- [Internal types](#internal-types)
  - [CandidateSlot](#candidateslot)
  - [CandidateResult](#candidateresult)
- [Compatibility](#compatibility)

---

## API-boundary types

These are Pydantic `BaseModel` subclasses and they all cross HTTP.
Renaming a field, removing a field, or changing a field's type is a
breaking change.

### `Compute`

Compute resource description nested inside a `JobManifest`. Tiny.

| Field | Type | Default | Populated by | Read by |
|---|---|---|---|---|
| `cpu` | `int` | required | API client | optimizer (capacity check) |
| `memory_gb` | `int` | required | API client | optimizer |
| `gpu` | `str \| None` | `None` | API client | optimizer (GPU-only path) |

Example:

```json
{
  "cpu": 4,
  "memory_gb": 16,
  "gpu": "A100"
}
```

---

### `JobManifest`

The `POST /jobs` request body. The frozen API-input contract.

| Field | Type | Default | Populated by | Read by |
|---|---|---|---|---|
| `job_id` | `str` | required | API client | orchestrator (decision log) |
| `deadline` | `datetime` | required | API client | orchestrator (slot grid horizon) |
| `compute` | `Compute` | required | API client | optimizer |
| `estimated_kwh` | `float` | required | API client | optimizer (carbon math) |
| `data_size_gb` | `float` | `0` | API client | optimizer (transfer carbon) |
| `source_region` | `str` | required | API client | optimizer (transfer baseline) |
| `allowed_regions` | `list[str]` | required | API client | orchestrator (slot grid) |
| `priority` | `Literal["low", "medium", "high"]` | `"medium"` | API client | budget gate |
| `team` | `str` | required | API client | budget gate, decision log |
| `mode` | `Literal["naive", "honest", "curtailment_only", "negative_price"]` | `"honest"` | API client | optimizer (scoring path) |

**Mode semantics:**

- `naive` — pretend the deterministic optimizer didn't run. Score
  every slot at the source region's intensity at deadline-floor-hour.
  Useful only as the baseline against which the other modes are
  compared.
- `honest` — full pipeline. Penalise transfer carbon, cold-start
  carbon, and use the marginal estimator with `fossil_pct` when
  available. The default and the recommended mode.
- `curtailment_only` — score only on the legacy `curtailment_mwh`
  heuristic. Kept for older tests; the negative-price signal supersedes
  it.
- `negative_price` — only consider slots where `is_negative_price` is
  true. When no slot is negative, the optimizer raises a refusal.

Example:

```json
{
  "job_id": "train-resnet-001",
  "deadline": "2026-05-10T18:00:00Z",
  "compute": {"cpu": 4, "memory_gb": 16, "gpu": "A100"},
  "estimated_kwh": 12.5,
  "data_size_gb": 50,
  "source_region": "DE",
  "allowed_regions": ["DE", "FR", "ES", "DK1", "NO2"],
  "priority": "medium",
  "team": "ml-platform",
  "mode": "honest"
}
```

---

### `CarbonComponents`

The four-part decomposition of a `Decision`'s carbon estimate. All
values are grams CO2.

| Field | Type | Default | Populated by | Read by |
|---|---|---|---|---|
| `execution_carbon_g` | `float` | required | optimizer | dashboard, agent narrative |
| `transfer_carbon_g` | `float` | required | optimizer | dashboard |
| `coldstart_carbon_g` | `float` | required | optimizer | dashboard |
| `total_carbon_g` | `float` | required | optimizer | dashboard, budget tracker |

Example:

```json
{
  "execution_carbon_g": 1850.4,
  "transfer_carbon_g": 120.0,
  "coldstart_carbon_g": 75.0,
  "total_carbon_g": 2045.4
}
```

---

### `RejectedAlternative`

A structured "considered but rejected" entry on a `Decision`. Populated
by the agent's narrative path so the dashboard can show *why* the
optimizer didn't pick a given alternative.

| Field | Type | Default | Populated by | Read by |
|---|---|---|---|---|
| `option` | `str` | required | LLM agent | dashboard ("considered" list) |
| `carbon_g` | `float` | required | LLM agent | dashboard |
| `reason` | `str` | required | LLM agent | dashboard |

Example:

```json
{
  "option": "FR @ 14:00 UTC",
  "carbon_g": 2400.0,
  "reason": "30% higher than chosen slot due to nuclear maintenance window"
}
```

---

### `Decision`

The `POST /jobs` response — what the optimizer returned plus the agent's
narrative scaffolding.

| Field | Type | Default | Populated by | Read by |
|---|---|---|---|---|
| `job_id` | `str` | required | orchestrator (echoes manifest) | API client |
| `region` | `str \| None` | required | optimizer (`None` on refusal) | API client, fleet sim |
| `start_time` | `datetime \| None` | required | optimizer (`None` on refusal) | API client, fleet sim |
| `components` | `CarbonComponents` | required | optimizer | API client |
| `naive_estimate_g` | `float` | required | optimizer (always computes naive baseline) | API client (savings comparison) |
| `honest_savings_g` | `float` | required | optimizer (`naive - total`) | dashboard headline |
| `curtailment_active` | `bool` | required | optimizer | dashboard badge |
| `budget_remaining_g` | `float` | required | budget tracker (post-deduction) | API client |
| `explanation` | `str` | required | LLM agent | dashboard, API client |
| `rejected_alternatives` | `list[RejectedAlternative]` | `[]` | LLM agent | dashboard |

`region == None` and `start_time == None` is the refusal shape — it
happens when `mode == "negative_price"` and no candidate slot has a
negative wholesale price within the deadline. The explanation field
still carries text; budget is unchanged.

Example:

```json
{
  "job_id": "train-resnet-001",
  "region": "NO2",
  "start_time": "2026-05-10T03:00:00Z",
  "components": {
    "execution_carbon_g": 437.5,
    "transfer_carbon_g": 200.0,
    "coldstart_carbon_g": 75.0,
    "total_carbon_g": 712.5
  },
  "naive_estimate_g": 4375.0,
  "honest_savings_g": 3662.5,
  "curtailment_active": false,
  "budget_remaining_g": 9287.5,
  "explanation": "Scheduled to NO2 at 03:00 UTC — Norwegian hydro intensity at 35 g/kWh, beating Germany's 350 g/kWh by an order of magnitude. Transfer adds 200 g for 50 GB across the EU backbone.",
  "rejected_alternatives": [
    {
      "option": "DK1 @ 03:00 UTC",
      "carbon_g": 1100.0,
      "reason": "Wind output forecasted lower; intensity 88 g/kWh"
    }
  ]
}
```

---

### `BudgetStatus`

The `GET /budgets/{team}` response.

| Field | Type | Default | Populated by | Read by |
|---|---|---|---|---|
| `team` | `str` | required | budget store (echo) | API client |
| `allocated_g` | `float` | required | budget store | API client |
| `consumed_g` | `float` | required | budget store (running total) | API client |
| `remaining_g` | `float` | required | budget store (`allocated - consumed`) | API client |
| `projected_overrun_pct` | `float` | required | budget projector | dashboard alert |

Example:

```json
{
  "team": "ml-platform",
  "allocated_g": 50000.0,
  "consumed_g": 12450.5,
  "remaining_g": 37549.5,
  "projected_overrun_pct": 0.0
}
```

---

### `LiveRegionState`

Single-region energy snapshot returned by `GET /live` (and
`GET /live/{region}`). Built by hydrating one `CandidateSlot` (region,
now-floor-hour) through every adapter, then projecting the slot to the
LiveRegionState shape. Map renderers consume `lat`/`lng`/`display_name`
directly.

The fields are grouped below by category for readability; in the
Pydantic model they appear in this order.

**Identity & timing:**

| Field | Type | Default | Populated by | Read by |
|---|---|---|---|---|
| `region` | `str` | required | live-snapshot builder | map renderer |
| `display_name` | `str` | required | `regions.json` (display_name) | map renderer (label) |
| `lat` | `float` | required | `regions.json` (lat) | map renderer (placement) |
| `lng` | `float` | required | `regions.json` (lng) | map renderer (placement) |
| `as_of` | `datetime` | required | live-snapshot builder (slot's `start_time`) | map renderer (freshness) |

**Carbon:**

| Field | Type | Default | Populated by | Read by |
|---|---|---|---|---|
| `intensity_g_per_kwh` | `float` | required | `slot.intensity_g_per_kwh` | map color ramp |
| `intensity_source` | `str` | required | `slot.intensity_source` | dashboard tooltip |
| `fossil_pct` | `float` | required | `slot.fossil_pct` | dashboard tooltip |
| `intensity_index` | `str \| None` | `None` | `slot.gb_intensity_index` (GB only) | dashboard tooltip (GB only) |
| `stale` | `bool` | `False` | `slot.stale` | map staleness badge |

**Wholesale price:**

| Field | Type | Default | Populated by | Read by |
|---|---|---|---|---|
| `day_ahead_price_eur_per_mwh` | `float` | `0.0` | `slot.day_ahead_price_eur_per_mwh` | dashboard, agent |
| `is_negative_price` | `bool` | `False` | `slot.is_negative_price` | map flag |
| `is_low_price` | `bool` | `False` | `slot.is_low_price` | map flag |
| `system_price_eur_per_mwh` | `float \| None` | `None` | `slot.system_price_eur_per_mwh` (GB only) | dashboard (GB only) |

**Generation mix (MW):**

| Field | Type | Default | Populated by | Read by |
|---|---|---|---|---|
| `wind_mw` | `float` | `0.0` | `slot.wind_mw` | dashboard, agent |
| `solar_mw` | `float` | `0.0` | `slot.solar_mw` | dashboard, agent |
| `nuclear_mw` | `float` | `0.0` | `slot.nuclear_mw` | dashboard, agent |
| `fossil_mw` | `float` | `0.0` | `slot.fossil_mw` | dashboard, agent |
| `total_generation_mw` | `float` | `0.0` | `slot.total_generation_mw` | dashboard |
| `renewable_share_pct` | `float` | `0.0` | live-snapshot builder (derived) | map color ramp |

**Weather:**

| Field | Type | Default | Populated by | Read by |
|---|---|---|---|---|
| `wind_speed_ms` | `float \| None` | `None` | `slot.wind_speed_ms` | dashboard |
| `cloud_cover_pct` | `float \| None` | `None` | `slot.cloud_cover_pct` | dashboard |
| `solar_ghi_w_m2` | `float \| None` | `None` | `slot.solar_ghi_w_m2` | dashboard |
| `weather_narrative` | `str` | `""` | `slot.weather_narrative` | dashboard tooltip |
| `weather_source` | `str` | `""` | `slot.weather_source` | dashboard tooltip |

**Cloud / GPU pricing:**

| Field | Type | Default | Populated by | Read by |
|---|---|---|---|---|
| `spot_price_usd_per_hour` | `float \| None` | `None` | `slot.spot_price_usd_per_hour` | dashboard |
| `gpu_spot_price_usd_per_hour` | `float \| None` | `None` | `slot.gpu_spot_price_usd_per_hour` | dashboard |
| `gpu_provider` | `str` | `""` | `slot.gpu_provider` | dashboard |
| `gpu_model` | `str` | `""` | `slot.gpu_model` | dashboard |
| `hetzner_price_eur_per_hour` | `float \| None` | `None` | `slot.hetzner_price_eur_per_hour` | dashboard |
| `gcp_price_usd_per_hour` | `float \| None` | `None` | `slot.gcp_price_usd_per_hour` | dashboard |

**SMARD subregion intensity (DE-only):**

| Field | Type | Default | Populated by | Read by |
|---|---|---|---|---|
| `subregion_intensity` | `dict[str, float]` | `{}` | `slot.subregion_intensity` (DE only) | dashboard (DE only) |

Example (compact, DE):

```json
{
  "region": "DE",
  "display_name": "Germany",
  "lat": 52.52,
  "lng": 13.40,
  "as_of": "2026-05-09T14:00:00Z",
  "intensity_g_per_kwh": 412.5,
  "intensity_source": "electricitymaps",
  "fossil_pct": 38.2,
  "stale": false,
  "day_ahead_price_eur_per_mwh": 42.1,
  "is_negative_price": false,
  "is_low_price": false,
  "wind_mw": 18450.0,
  "solar_mw": 22100.0,
  "nuclear_mw": 0.0,
  "fossil_mw": 21800.0,
  "total_generation_mw": 64200.0,
  "renewable_share_pct": 63.2,
  "wind_speed_ms": 7.2,
  "cloud_cover_pct": 45,
  "solar_ghi_w_m2": 480,
  "weather_narrative": "",
  "weather_source": "open_meteo",
  "spot_price_usd_per_hour": 0.038,
  "gpu_spot_price_usd_per_hour": 0.42,
  "gpu_provider": "vast_ai",
  "gpu_model": "RTX 4090",
  "hetzner_price_eur_per_hour": 0.0095,
  "gcp_price_usd_per_hour": 0.094,
  "subregion_intensity": {
    "50Hertz": 64200.0,
    "Amprion": 64200.0,
    "TenneT": 64200.0,
    "TransnetBW": 64200.0
  }
}
```

---

### `LiveSnapshot`

Bundle returned by `GET /live` — every region in one payload.

| Field | Type | Default | Populated by | Read by |
|---|---|---|---|---|
| `fetched_at` | `datetime` | required | live-snapshot builder | dashboard (freshness) |
| `regions` | `list[LiveRegionState]` | required | live-snapshot builder | dashboard, map renderer |

Example:

```json
{
  "fetched_at": "2026-05-09T14:00:12Z",
  "regions": [
    { "region": "DE", "...": "..." },
    { "region": "DK1", "...": "..." },
    { "region": "FR", "...": "..." }
  ]
}
```

---

### `SustainabilityRegionState`

Per-region sustainability projection returned by `GET /sustainability/{region}`.
Aggregates ~40 sources covering grid carbon, country annual carbon,
renewable share, water stress, drought, air quality, community burden,
e-waste recycling, embodied-carbon reference, and operator + regulatory
badges. Field-level provenance is in the `*_source` strings; the
`attributions` list cites every upstream per CC-BY / OGL / Etalab /
Copernicus / IEA terms. See [`sustainability-sources.md`](sustainability-sources.md).

| Field | Type | Default | Source category |
|---|---|---|---|
| `region` | `str` | required | identity |
| `display_name` | `str` | required | identity |
| `lat` | `float` | required | identity |
| `lng` | `float` | required | identity |
| `as_of` | `datetime` | required | identity |
| `grid_intensity_g_per_kwh` | `float` | required | live grid carbon (Electricity Maps / NESO / Energinet / RTE / CAISO / EIA) |
| `grid_intensity_source` | `str` | required | which adapter populated `grid_intensity_g_per_kwh` |
| `grid_intensity_annual_g_per_kwh` | `float \| None` | `None` | annual fallback (Ember Climate / World Bank / GHG Protocol) |
| `grid_intensity_annual_source` | `str` | `""` | which adapter populated the annual figure |
| `fossil_pct` | `float` | `0.0` | grid mix |
| `renewable_share_pct` | `float` | `0.0` | derived from generation MW |
| `country_renewable_share_pct` | `float \| None` | `None` | country-level annual share |
| `country_grid_intensity_g_per_kwh` | `float \| None` | `None` | country-level annual intensity |
| `regional_emissions_inventory_mt` | `float \| None` | `None` | Climate TRACE |
| `water_stress_score` | `float \| None` | `None` | WRI Aqueduct BWS |
| `water_stress_label` | `str` | `""` | low / low-medium / medium-high / high / extreme-high |
| `drought_status` | `str` | `""` | JRC EDO / US Drought Monitor categorical |
| `streamflow_anomaly_pct` | `float \| None` | `None` | USGS / national hydrology |
| `air_quality_pm25_ug_m3` | `float \| None` | `None` | OpenAQ |
| `air_quality_no2_ug_m3` | `float \| None` | `None` | OpenAQ |
| `air_quality_aqi` | `int \| None` | `None` | OpenAQ / national AQI |
| `air_quality_source` | `str` | `""` | provenance for AQ fields |
| `community_burden_percentile` | `float \| None` | `None` | EPA EJScreen (US) / equivalent EU index |
| `ewaste_recycling_pct` | `float \| None` | `None` | Eurostat env_waselee / UN Global E-waste Monitor |
| `ewaste_kg_per_capita` | `float \| None` | `None` | same source |
| `embodied_kgco2e_reference_server` | `float \| None` | `None` | Boavizta LCA |
| `embodied_source` | `str` | `""` | provenance for embodied figure |
| `operator_targets` | `list[str]` | `[]` | RE100, SBTi, 24/7 CFE, etc. |
| `regulatory_disclosures` | `list[str]` | `[]` | EU 2024/1364, EnEfG, IFRS S2, CA SB 253/261, EPA GHGRP |
| `eu_coc_participant` | `bool` | `False` | EU Code of Conduct for Energy Efficiency in DCs |
| `cndcp_signatory` | `bool` | `False` | Climate Neutral Data Centre Pact |
| `attributions` | `list[str]` | `[]` | full upstream citation list |

Every field except identity, `as_of`, and the `grid_intensity_*` pair is
optional — adapters that lack a key or fail upstream simply leave their
field at the default.

### `SustainabilitySnapshot`

Bundle returned by `GET /sustainability`.

| Field | Type | Default | Read by |
|---|---|---|---|
| `fetched_at` | `datetime` | required | dashboard (freshness) |
| `regions` | `list[SustainabilityRegionState]` | required | dashboard, sustainability page |
| `methodology` | `list[str]` | `[]` | dashboard footnote (ISO / GHG Protocol references) |
| `sources` | `list[str]` | `[]` | attribution panel |

Example: see [`api.md`](api.md#get-sustainability) for a full response body.

---

## Internal types

These are `@dataclass`-decorated, never serialised over HTTP, and only
exist to communicate between adapters / orchestrator / optimizer.
Renaming or restructuring is allowed, but the orchestrator and every
adapter need to be updated together.

### `CandidateSlot`

The unified slot shape from integration spec §2. The orchestrator
builds a `(region × hour)` grid up to the deadline; every adapter
hydrates the list in place. The optimizer reads the populated slots
and never knows which adapter produced what.

The 50-ish fields are organised below by ownership (which adapter
category writes them).

**Identity (immutable after construction):**

| Field | Type | Default | Written by | Boundary |
|---|---|---|---|---|
| `region` | `str` | required | orchestrator (slot construction) | internal |
| `start_time` | `datetime` | required | orchestrator | internal |

**Carbon (ElectricityMaps + government TSO sources):**

| Field | Type | Default | Written by | Boundary |
|---|---|---|---|---|
| `intensity_g_per_kwh` | `float` | `0.0` | electricitymaps, uk_carbon_intensity, energinet, rte_eco2mix, eia, caiso, statnett | exposed via LiveRegionState |
| `fossil_pct` | `float` | `0.0` | electricitymaps, eia, caiso (uk_carbon_intensity force-zeroes) | exposed via LiveRegionState |
| `intensity_source` | `str` | `"pending"` | every carbon adapter | exposed via LiveRegionState |

`intensity_source` values currently in use: `pending` (default),
`electricitymaps`, `fallback`, `uk_carbon_intensity`, `energinet`,
`rte_eco2mix`, `eia`, `caiso`, `statnett`, `entsoe_derived` (reserved,
not currently emitted).

**Generation mix (ENTSO-E + national TSO sources):**

| Field | Type | Default | Written by | Boundary |
|---|---|---|---|---|
| `wind_mw` | `float` | `0.0` | entsoe_generation, ree_spain, rte_eco2mix, eia, caiso | exposed via LiveRegionState |
| `solar_mw` | `float` | `0.0` | entsoe_generation, ree_spain, rte_eco2mix, eia, caiso | exposed via LiveRegionState |
| `nuclear_mw` | `float` | `0.0` | entsoe_generation, ree_spain, rte_eco2mix, eia, caiso | exposed via LiveRegionState |
| `fossil_mw` | `float` | `0.0` | entsoe_generation, ree_spain, rte_eco2mix, eia, caiso | exposed via LiveRegionState |
| `total_generation_mw` | `float` | `0.0` | entsoe_generation, ree_spain, rte_eco2mix, eia, caiso, statnett | exposed via LiveRegionState |

**Wholesale price:**

| Field | Type | Default | Written by | Boundary |
|---|---|---|---|---|
| `day_ahead_price_eur_per_mwh` | `float` | `0.0` | energy_charts, entsoe_prices, elexon_bmrs (only when 0) | exposed via LiveRegionState |
| `is_negative_price` | `bool` | `False` | energy_charts, entsoe_prices, elexon_bmrs | exposed via LiveRegionState |
| `is_low_price` | `bool` | `False` | energy_charts, entsoe_prices, elexon_bmrs | exposed via LiveRegionState |

**Compute capacity (cloud spot pricing):**

| Field | Type | Default | Written by | Boundary |
|---|---|---|---|---|
| `spot_price_usd_per_hour` | `float \| None` | `None` | aws_spot, aws_pricing_bulk (only if None), azure_retail (only if None) | exposed via LiveRegionState |
| `spot_capacity_signal` | `float` | `1.0` | aws_spot (computed), aws_pricing_bulk (sets neutral 1.0), azure_retail (sets neutral 1.0) | internal — optimizer-only |

**Weather:**

| Field | Type | Default | Written by | Boundary |
|---|---|---|---|---|
| `wind_speed_ms` | `float \| None` | `None` | open_meteo, visual_crossing, openweathermap, tomorrow_io, nasa_power | exposed via LiveRegionState |
| `cloud_cover_pct` | `float \| None` | `None` | open_meteo, visual_crossing, openweathermap, tomorrow_io, nasa_power | exposed via LiveRegionState |
| `solar_ghi_w_m2` | `float \| None` | `None` | visual_crossing, nasa_power | exposed via LiveRegionState |
| `solar_dni_w_m2` | `float \| None` | `None` | (declared but not currently written) | exposed via LiveRegionState (would be) |
| `weather_narrative` | `str` | `""` | open_meteo (always), visual_crossing/openweathermap/tomorrow_io (only if empty) | exposed via LiveRegionState |
| `weather_source` | `str` | `""` | visual_crossing/openweathermap/tomorrow_io/nasa_power (only if empty) | exposed via LiveRegionState |

**GB-only:**

| Field | Type | Default | Written by | Boundary |
|---|---|---|---|---|
| `gb_intensity_index` | `str` | `""` | uk_carbon_intensity (only when GB) | exposed via LiveRegionState as `intensity_index` |
| `system_price_eur_per_mwh` | `float \| None` | `None` | elexon_bmrs (only when GB) | exposed via LiveRegionState |

**DE-only:**

| Field | Type | Default | Written by | Boundary |
|---|---|---|---|---|
| `subregion_intensity` | `dict[str, float]` | `{}` | smard (only when DE) | exposed via LiveRegionState |

The dict key set is always `{"50Hertz", "Amprion", "TenneT",
"TransnetBW"}` when populated.

**GPU pricing (cheapest-of-three contract):**

| Field | Type | Default | Written by | Boundary |
|---|---|---|---|---|
| `gpu_spot_price_usd_per_hour` | `float \| None` | `None` | vast_ai, runpod, lambda_labs (only when cheaper) | exposed via LiveRegionState |
| `gpu_provider` | `str` | `""` | vast_ai, runpod, lambda_labs (whoever wins) | exposed via LiveRegionState |
| `gpu_model` | `str` | `""` | vast_ai, runpod, lambda_labs (whoever wins) | exposed via LiveRegionState |

**Cross-cloud triangulation:**

| Field | Type | Default | Written by | Boundary |
|---|---|---|---|---|
| `hetzner_price_eur_per_hour` | `float \| None` | `None` | hetzner | exposed via LiveRegionState |
| `gcp_price_usd_per_hour` | `float \| None` | `None` | gcp_pricing | exposed via LiveRegionState |

**Static context (Climate TRACE):**

| Field | Type | Default | Written by | Boundary |
|---|---|---|---|---|
| `regional_emissions_inventory_mt` | `float \| None` | `None` | climate_trace | internal — agent narrative only |

**Provenance:**

| Field | Type | Default | Written by | Boundary |
|---|---|---|---|---|
| `fetched_at` | `datetime \| None` | `None` | electricitymaps, uk_carbon_intensity, energinet, rte_eco2mix, eia, caiso, statnett | internal |
| `stale` | `bool` | `False` | electricitymaps (fallback path), uk_carbon_intensity (failed fetch with no upstream value) | exposed via LiveRegionState |

**Legacy / reserved:**

| Field | Type | Default | Written by | Boundary |
|---|---|---|---|---|
| `curtailment_mwh` | `float` | `0.0` | (no current adapter writes this) | internal — used by optimizer's `curtailment_only` mode |

`curtailment_mwh` is the legacy curtailment heuristic, kept for the
`curtailment_only` mode and older tests. The negative-price signal
supersedes it in normal use.

Example (Python repr, DK1 in a typical hour):

```python
CandidateSlot(
    region="DK1",
    start_time=datetime(2026, 5, 10, 3, 0, tzinfo=timezone.utc),

    # carbon
    intensity_g_per_kwh=88.4,
    fossil_pct=12.1,
    intensity_source="energinet",

    # generation mix (DK1 is wind-heavy)
    wind_mw=3450.0,
    solar_mw=0.0,
    nuclear_mw=0.0,
    fossil_mw=620.0,
    total_generation_mw=4070.0,

    # price
    day_ahead_price_eur_per_mwh=-2.5,
    is_negative_price=True,
    is_low_price=True,

    # cloud spot
    spot_price_usd_per_hour=0.034,
    spot_capacity_signal=0.97,

    # weather
    wind_speed_ms=11.2,
    cloud_cover_pct=78.0,
    solar_ghi_w_m2=0.0,
    solar_dni_w_m2=None,
    weather_narrative="strong wind",
    weather_source="open_meteo",

    # GB-only — empty on DK1
    gb_intensity_index="",
    system_price_eur_per_mwh=None,

    # DE-only — empty on DK1
    subregion_intensity={},

    # GPU
    gpu_spot_price_usd_per_hour=0.41,
    gpu_provider="vast_ai",
    gpu_model="RTX 4090",

    # cross-cloud
    hetzner_price_eur_per_hour=0.0095,
    gcp_price_usd_per_hour=None,

    # context
    regional_emissions_inventory_mt=14.2,

    # provenance
    fetched_at=datetime(2026, 5, 9, 14, 0, 12, tzinfo=timezone.utc),
    stale=False,

    # legacy
    curtailment_mwh=0.0,
)
```

---

### `CandidateResult`

The optimizer's per-slot scoring output. Internal — never crosses HTTP.

| Field | Type | Default | Written by | Read by |
|---|---|---|---|---|
| `slot` | `CandidateSlot` | required | optimizer (echoes input slot) | optimizer (winner selection), agent |
| `execution_g` | `float` | required | optimizer | Decision builder |
| `transfer_g` | `float` | required | optimizer | Decision builder |
| `coldstart_g` | `float` | required | optimizer | Decision builder |
| `total_g` | `float` | required | optimizer (`= execution + transfer + coldstart`) | optimizer (sort key) |
| `naive_g` | `float` | required | optimizer (`naive` mode score for the same slot) | Decision (`naive_estimate_g`) |
| `curtailment_active` | `bool` | required | optimizer (legacy curtailment trigger) | Decision |
| `negative_price_active` | `bool` | `False` | optimizer (mirror of `slot.is_negative_price`) | Decision (refusal logic for `mode=negative_price`) |

The optimizer ranks `CandidateResult`s by `total_g` ascending and the
top entry becomes the `Decision`.

---

## Compatibility

### Breaking changes

These changes break the API contract or the optimizer/adapter pact and
require coordinated updates across the repo:

- **Renaming any field** on a Pydantic model (`Compute`, `JobManifest`,
  `Decision`, `BudgetStatus`, `LiveRegionState`, `LiveSnapshot`,
  `CarbonComponents`, `RejectedAlternative`). Renames change the wire
  payload — every API client breaks.
- **Changing a field's type** (e.g. making `region` required when it's
  currently `str | None`, narrowing a numeric field to int).
- **Removing a value from `JobManifest.mode`** or the `priority`
  literal. Existing clients sending the removed value get a 422.
- **Removing a field from `CandidateSlot`** that adapters or the
  optimizer reference. Even though `CandidateSlot` is internal, removing
  a field is equivalent to removing an adapter's owned field.
- **Renaming an `intensity_source` string value** (e.g. changing
  `"energinet"` to `"energidataservice"`). The map renderer's tooltip
  and any persisted decision logs depend on the literal value.
- **Reordering adapters in `all_adapters()`** — listed under the
  hydration order rules in [`adapters.md`](./adapters.md). Reordering
  silently flips override semantics.

### Safe changes

These are additive and don't break existing consumers:

- **Adding an optional field** to a Pydantic model (with a default).
  Existing clients that don't know about the field continue to work.
- **Adding a new field to `CandidateSlot`** with a default. Existing
  adapters keep mutating their owned subset; the new field stays at
  default unless a new adapter writes it.
- **Adding a new adapter** that writes already-existing fields,
  provided you put it in the correct slot in `all_adapters()` and it
  obeys the appropriate "don't overwrite" / "only when cheaper" rule
  for those fields.
- **Adding a new value to `intensity_source`** — consumers (dashboard
  tooltip, decision log) treat it as an opaque string; only the carbon
  adapter ordering depends on specific values, and only a few
  adapters' "don't overwrite" gates check specific strings (CAISO
  checks for `"eia"`, statnett checks for `"pending"` and
  `"fallback"`). Adding a brand-new value doesn't trip those.
- **Tightening a docstring** or adding a comment.
- **Changing default behaviour of an adapter** (e.g. swapping a
  reference price, raising a TTL) provided the field types and
  ownership rules don't change.
