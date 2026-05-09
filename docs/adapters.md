# Adapters — Internal Reference

This is the engineer-facing reference for every data-source adapter wired
into GreenShift. The user-facing companion (signup links, curl smoke
tests) lives in [`HOW_TO_USE.md`](../HOW_TO_USE.md). What you'll find here
instead: the contract, the hydration order, per-adapter quirks, the
exact fields each adapter owns, the silent-skip triggers, and the rules
for adding a new one without breaking the pipeline.

There are 27 adapters. They run in a fixed order and mutate a shared list
of [`CandidateSlot`](../api/contracts.py) objects in place. The optimizer
consumes the slots; it has no idea which adapter wrote what.

---

## Table of contents

- [The Adapter Protocol](#the-adapter-protocol)
- [The regions helper](#the-regions-helper)
- [The cache wrapper](#the-cache-wrapper)
- [Hydration order](#hydration-order)
- [Silent-skip contract](#silent-skip-contract)
- [Mutate-in-place contract](#mutate-in-place-contract)
- [Per-adapter map (table)](#per-adapter-map)
- [Per-adapter sections](#per-adapter-sections)
  - [electricitymaps](#electricitymaps--apiadapterscarbonpy)
  - [uk_carbon_intensity](#uk_carbon_intensity--apiadaptersuk_carbon_intensitypy)
  - [energinet](#energinet--apiadaptersenerginetpy)
  - [energy_charts](#energy_charts--apiadaptersenergy_chartspy)
  - [entsoe_prices](#entsoe_prices--apiadaptersentsoe_pricespy)
  - [elexon_bmrs](#elexon_bmrs--apiadapterselexon_bmrspy)
  - [entsoe_generation](#entsoe_generation--apiadaptersentsoe_generationpy)
  - [smard](#smard--apiadapterssmardpy)
  - [ree_spain](#ree_spain--apiadaptersree_spainpy)
  - [rte_eco2mix](#rte_eco2mix--apiadaptersrte_francepy)
  - [eia](#eia--apiadapterseiapy)
  - [caiso](#caiso--apiadapterscaisopy)
  - [statnett](#statnett--apiadaptersstatnettpy)
  - [climate_trace](#climate_trace--apiadaptersclimate_tracepy)
  - [aws_spot](#aws_spot--apiadaptersaws_spotpy)
  - [aws_pricing_bulk](#aws_pricing_bulk--apiadaptersaws_pricing_bulkpy)
  - [azure_retail](#azure_retail--apiadaptersazure_retailpy)
  - [gcp_pricing](#gcp_pricing--apiadaptersgcp_pricingpy)
  - [hetzner](#hetzner--apiadaptershetznerpy)
  - [vast_ai](#vast_ai--apiadaptersvast_aipy)
  - [runpod](#runpod--apiadaptersrunpodpy)
  - [lambda_labs](#lambda_labs--apiadapterslambda_labspy)
  - [open_meteo](#open_meteo--apiadaptersweatherpy)
  - [visual_crossing](#visual_crossing--apiadaptersvisual_crossingpy)
  - [openweathermap](#openweathermap--apiadaptersopenweathermappy)
  - [tomorrow_io](#tomorrow_io--apiadapterstomorrowiopy)
  - [nasa_power](#nasa_power--apiadaptersnasa_powerpy)
- [Extending the pipeline](#extending-the-pipeline)

---

## The Adapter Protocol

Every adapter is a duck-typed class implementing
[`api.adapters.base.Adapter`](../api/adapters/base.py). Two members,
nothing else:

```python
from typing import Protocol
from api.contracts import CandidateSlot


class Adapter(Protocol):
    name: str

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        ...
```

- `name` — short, stable identifier. Used as the value of
  `slot.intensity_source` / `slot.weather_source` / `slot.gpu_provider`
  (depending on what the adapter writes), as a SQLite cache-key prefix,
  and as the logger suffix.
- `hydrate(slots)` — async. Takes a list of `CandidateSlot` instances and
  returns the same list, mutated in place. Must never raise; see the
  [silent-skip contract](#silent-skip-contract) below.

Adapters never call other adapters. They never read `slot` fields they
don't own except for the explicit "don't overwrite" comparisons each
adapter documents. There is no DI, no event bus — just a list mutated
once per pipeline run.

## The regions helper

```python
from api.adapters.base import regions
```

[`regions()`](../api/adapters/base.py) reads
[`regions.json`](../regions.json) once per process, returns the parsed
mapping `{region_code: {emaps, entsoe_eic, lat, lng, aws_region,
azure_region, display_name, eia_respondent?}}`.

There are 20 regions: 15 EU (`DE`, `DK1`, `ES`, `RO`, `FR`, `GB`, `NL`,
`BE`, `AT`, `PT`, `IT-NORD`, `PL`, `SE3`, `FI`, `NO2`) and 5 US
(`US-CAL`, `US-TEX`, `US-NY`, `US-MIDA`, `US-NW`). US regions carry an
extra `eia_respondent` key (`CISO`, `ERCO`, `NYIS`, `PJM`, `BPAT`).

`base.py` also exports `round_hour(dt)` — floors a datetime to the hour,
used by adapters that bucket sub-hour samples into hourly slots.

## The cache wrapper

```python
async def cached_fetch(
    key: str,
    ttl_seconds: float,
    fetcher: Callable[[], Awaitable[Any]],
) -> Any
```

Located in [`api.adapters.cache`](../api/adapters/cache.py). Backed by
the `cache` table in `greenshift.db` (SQLite). Returns the cached value
if it's younger than `ttl_seconds`, otherwise calls `fetcher()`,
`json.dumps`-stores the result, returns it.

Every external HTTP call in every adapter goes through `cached_fetch`.
This is how the demo survives flaky conference Wi-Fi: the pre-warm
script ([`scripts/prewarm_cache.py`](../scripts/prewarm_cache.py))
populates the cache once, every subsequent call is a SQLite read.

Conventions for the `key` parameter:

- Prefix with the adapter `name` (or a stable abbreviation):
  `emaps:ci:DE`, `entsoe:gen:10Y1001A1001A83F`, `vast_ai:rtx4090:eu`.
- Include every parameter that affects the result (zone, instance type,
  date). Stale data because two callers shared a key would be
  unrecoverable from the cache.
- Lowercase, colon-separated.

## Hydration order

[`api.adapters.all_adapters()`](../api/adapters/__init__.py) returns a
freshly-instantiated list in priority order. Both
[`api.orchestrator`](../api/orchestrator.py) and
[`scripts/prewarm_cache.py`](../scripts/prewarm_cache.py) iterate that
single list, so the demo and production paths exercise the same
sequence.

The order is **load-bearing**. Most adapters only fill empty fields, so
running an "override" source after the broad source means the override
wins. Concretely:

1. **Carbon intensity sources first.** ElectricityMaps runs first
   because it covers every EU/US zone in `regions.json`. Then the
   government TSO sources run after — UK Carbon Intensity (NESO, GB
   only), Energinet (DK1 only). Those override per region with cleaner
   data than EMaps's free-tier-locked single zone constraint allows.
2. **Wholesale prices.** Energy-Charts (no-auth, EU bidding zones) →
   ENTSO-E day-ahead (overrides Energy-Charts when `ENTSOE_TOKEN` is
   set) → Elexon BMRS (GB only, settled-only).
3. **Generation mix.** ENTSO-E generation first as the broad EU source,
   then SMARD (DE subregions), REE (ES — only when ENTSO-E left the mix
   at zero), RTE (FR — overrides ENTSO-E for France).
4. **US grid.** EIA (all five US BAs when `EIA_API_KEY` is set), then
   CAISO as the no-auth backstop for California (only fills when EIA
   didn't already write `intensity_source = "eia"`).
5. **Norway backstop.** Statnett. Sets a 35 g/kWh national-average
   intensity for NO2 only when no upstream adapter populated a real
   value.
6. **Static context.** Climate TRACE — annual emissions inventory,
   never used for scheduling.
7. **Cloud pricing.** AWS Spot (boto3, current spot prices) → AWS
   Pricing Bulk (anonymous on-demand, only fills when boto3 didn't) →
   Azure Retail → GCP → Hetzner.
8. **GPU pricing.** Vast.ai → RunPod → Lambda Labs. The cheapest of the
   three wins via in-place comparison; whoever the cheapest is records
   their name in `gpu_provider`.
9. **Weather.** Open-Meteo first (primary, free, no auth). Then Visual
   Crossing / OpenWeatherMap / Tomorrow.io fill weather fields the
   primary missed. NASA POWER runs last as the climatological-median
   tail-fallback.

If you reorder this list you must walk through every adapter's
"don't overwrite" rule and re-prove that the right source wins per
region. Don't reorder casually.

## Silent-skip contract

Every adapter MUST catch all exceptions in `hydrate()`. The optimizer
treats default field values (`0`, `0.0`, `None`, `""`) as
"signal unavailable", so a failure in any adapter degrades gracefully —
the pipeline still produces a `Decision`.

Concretely, every adapter in this repo:

- Logs at WARNING when an external HTTP call fails (INFO when the
  failure is expected on the free tier — e.g. ElectricityMaps's paid
  power-breakdown 401, GCP missing API key).
- Returns `slots` unchanged on a top-level failure.
- Wraps the per-slot mutation block in a `try/except` where the
  per-slot work is non-trivial (Hetzner, AWS bulk, GCP) so a single bad
  region doesn't break the rest.
- Never re-raises.

This is enforced by convention, not a base class. When adding an
adapter, the first thing the test suite checks is "does it skip cleanly
when the env var is missing".

## Mutate-in-place contract

Adapters are tightly scoped owners of specific fields on `CandidateSlot`.
The rules:

1. **Read what you own + a small set of comparison fields.** The carbon
   adapters read `slot.intensity_source` to decide whether to override.
   The GPU adapters read `slot.gpu_spot_price_usd_per_hour` for the
   cheapest-of-three comparison. The weather backups read each weather
   field they fill to gate on `is None`. That's it.
2. **Write only fields you own.** The exact owned-set is documented in
   each per-adapter section below.
3. **"Don't overwrite" is per-adapter.** Some adapters always set their
   fields (ElectricityMaps, ENTSO-E generation, Open-Meteo). Some only
   fill when the slot field is at its default (REE, RTE, UK CI for
   `fossil_pct`, every weather backup, AWS Pricing Bulk, Azure Retail).
   Some only fill when the new value is strictly cheaper (the three GPU
   adapters). The per-adapter table maps each one.
4. **Never mutate a slot's `region` or `start_time`.** Those are
   identity. Mutating them silently corrupts the candidate grid.

---

## Per-adapter map

| Adapter | Class | `name` | Fields owned | Silent-skip when |
|---|---|---|---|---|
| [electricitymaps](#electricitymaps--apiadapterscarbonpy) | `ElectricityMapsAdapter` | `electricitymaps` | `intensity_g_per_kwh`, `fossil_pct`, `intensity_source`, `fetched_at`, `stale` | `ELECTRICITYMAPS_TOKEN` unset; HTTP failure → `intensity_source="fallback"`, `stale=True` |
| [uk_carbon_intensity](#uk_carbon_intensity--apiadaptersuk_carbon_intensitypy) | `UKCarbonIntensityAdapter` | `uk_carbon_intensity` | `intensity_g_per_kwh`, `intensity_source`, `gb_intensity_index`, `fossil_pct` (forced 0), `fetched_at`, `stale` | No GB slot in batch; HTTP failure |
| [energinet](#energinet--apiadaptersenerginetpy) | `EnerginetAdapter` | `energinet` | `intensity_g_per_kwh`, `intensity_source`, `fetched_at` | No DK1 slot in batch; both fetches fail |
| [energy_charts](#energy_charts--apiadaptersenergy_chartspy) | `EnergyChartsAdapter` | `energy_charts` | `day_ahead_price_eur_per_mwh`, `is_negative_price`, `is_low_price` | Region not in DE/DK1/ES/FR/RO; HTTP failure |
| [entsoe_prices](#entsoe_prices--apiadaptersentsoe_pricespy) | `ENTSOEPricesAdapter` | `entsoe_prices` | `day_ahead_price_eur_per_mwh`, `is_negative_price`, `is_low_price` | `ENTSOE_TOKEN` unset; entsoe-py error |
| [elexon_bmrs](#elexon_bmrs--apiadapterselexon_bmrspy) | `ElexonBMRSAdapter` | `elexon_bmrs` | `system_price_eur_per_mwh`, `is_negative_price`, `is_low_price`, `day_ahead_price_eur_per_mwh` (only if 0) | No GB slot; all 3 dates fail |
| [entsoe_generation](#entsoe_generation--apiadaptersentsoe_generationpy) | `ENTSOEGenerationAdapter` | `entsoe_generation` | `wind_mw`, `solar_mw`, `nuclear_mw`, `fossil_mw`, `total_generation_mw` | `ENTSOE_TOKEN` unset; entsoe-py error |
| [smard](#smard--apiadapterssmardpy) | `SMARDAdapter` | `smard` | `subregion_intensity` | No DE slot; HTTP failure |
| [ree_spain](#ree_spain--apiadaptersree_spainpy) | `REEAdapter` | `ree_spain` | `wind_mw`, `solar_mw`, `nuclear_mw`, `fossil_mw`, `total_generation_mw` (only if 0) | No ES slot; both granularity tries fail |
| [rte_eco2mix](#rte_eco2mix--apiadaptersrte_francepy) | `RTEFranceAdapter` | `rte_eco2mix` | `intensity_g_per_kwh`, `intensity_source`, `wind_mw`, `solar_mw`, `nuclear_mw`, `fossil_mw`, `total_generation_mw`, `fetched_at` | No FR slot; HTTP failure |
| [eia](#eia--apiadapterseiapy) | `EIAAdapter` | `eia` | `intensity_g_per_kwh`, `intensity_source`, `fossil_pct`, `wind_mw`, `solar_mw`, `nuclear_mw`, `fossil_mw`, `total_generation_mw`, `fetched_at` | `EIA_API_KEY` unset; no US region in batch |
| [caiso](#caiso--apiadapterscaisopy) | `CAISOAdapter` | `caiso` | `intensity_g_per_kwh`, `intensity_source`, `fossil_pct`, `wind_mw`, `solar_mw`, `nuclear_mw`, `fossil_mw`, `total_generation_mw`, `fetched_at` | No US-CAL slot; CSV fetch fails |
| [statnett](#statnett--apiadaptersstatnettpy) | `StatnettAdapter` | `statnett` | `intensity_g_per_kwh`, `intensity_source`, `total_generation_mw`, `fetched_at` | No NO2 slot; HTTP failure |
| [climate_trace](#climate_trace--apiadaptersclimate_tracepy) | `ClimateTRACEAdapter` | `climate_trace` | `regional_emissions_inventory_mt` | HTTP failure; payload shape unparseable |
| [aws_spot](#aws_spot--apiadaptersaws_spotpy) | `AWSSpotAdapter` | `aws_spot` | `spot_price_usd_per_hour`, `spot_capacity_signal` | `boto3` not installed; AWS creds missing |
| [aws_pricing_bulk](#aws_pricing_bulk--apiadaptersaws_pricing_bulkpy) | `AWSPricingBulkAdapter` | `aws_pricing_bulk` | `spot_price_usd_per_hour` (only if `None`), `spot_capacity_signal` (set to 1.0) | HTTP failure; SKU not found |
| [azure_retail](#azure_retail--apiadaptersazure_retailpy) | `AzureRetailAdapter` | `azure_retail` | `spot_price_usd_per_hour` (only if `None`), `spot_capacity_signal` (set to 1.0) | HTTP failure |
| [gcp_pricing](#gcp_pricing--apiadaptersgcp_pricingpy) | `GCPPricingAdapter` | `gcp_pricing` | `gcp_price_usd_per_hour` | `GCP_API_KEY` unset; SKU paging fails |
| [hetzner](#hetzner--apiadaptershetznerpy) | `HetznerAdapter` | `hetzner` | `hetzner_price_eur_per_hour` | `HETZNER_API_TOKEN` unset; HTTP failure |
| [vast_ai](#vast_ai--apiadaptersvast_aipy) | `VastAIAdapter` | `vast_ai` | `gpu_spot_price_usd_per_hour`, `gpu_provider`, `gpu_model` (only when cheaper) | `VAST_AI_API_KEY` unset; HTTP failure |
| [runpod](#runpod--apiadaptersrunpodpy) | `RunPodAdapter` | `runpod` | `gpu_spot_price_usd_per_hour`, `gpu_provider`, `gpu_model` (only when cheaper) | `RUNPOD_API_KEY` unset; GraphQL failure |
| [lambda_labs](#lambda_labs--apiadapterslambda_labspy) | `LambdaLabsAdapter` | `lambda_labs` | `gpu_spot_price_usd_per_hour`, `gpu_provider`, `gpu_model` (only when cheaper) | `LAMBDA_LABS_API_KEY` unset; HTTP failure |
| [open_meteo](#open_meteo--apiadaptersweatherpy) | `OpenMeteoAdapter` | `open_meteo` | `wind_speed_ms`, `cloud_cover_pct`, `weather_narrative` | HTTP failure (per region) |
| [visual_crossing](#visual_crossing--apiadaptersvisual_crossingpy) | `VisualCrossingAdapter` | `visual_crossing` | `wind_speed_ms`, `cloud_cover_pct`, `solar_ghi_w_m2`, `weather_source`, `weather_narrative` (only if empty) | `VISUALCROSSING_API_KEY` unset |
| [openweathermap](#openweathermap--apiadaptersopenweathermappy) | `OpenWeatherMapAdapter` | `openweathermap` | `wind_speed_ms`, `cloud_cover_pct`, `weather_source`, `weather_narrative` (only if empty) | `OPENWEATHERMAP_API_KEY` unset |
| [tomorrow_io](#tomorrow_io--apiadapterstomorrowiopy) | `TomorrowIOAdapter` | `tomorrow_io` | `wind_speed_ms`, `cloud_cover_pct`, `weather_source`, `weather_narrative` (only if empty) | `TOMORROWIO_API_KEY` unset |
| [nasa_power](#nasa_power--apiadaptersnasa_powerpy) | `NASAPowerAdapter` | `nasa_power` | `solar_ghi_w_m2`, `wind_speed_ms`, `cloud_cover_pct`, `weather_source` (only if empty) | HTTP failure (per region) |

---

## Per-adapter sections

### electricitymaps — [`api/adapters/carbon.py`](../api/adapters/carbon.py)

**Class:** `ElectricityMapsAdapter`

**Endpoints used:**
- `GET https://api.electricitymap.org/v3/carbon-intensity/forecast?zone={zone}` (free tier)
- `GET https://api.electricitymap.org/v3/power-breakdown/forecast?zone={zone}` (paid tier — 401s on free, expected)
- `GET https://api.electricitymap.org/v3/power-breakdown/latest?zone={zone}` (free tier)

Plus a legacy `latest()` helper at `/carbon-intensity/latest` and
`/power-breakdown/latest`, kept for the older orchestrator path.

**Auth:** `ELECTRICITYMAPS_TOKEN` env var (`auth-token` header). The
free tier locks tokens to a single zone, but the adapter still tries
every region — failures fall back to a constant.

**Cache:** TTL 3600s. Keys: `emaps:ci:{zone}`, `emaps:pb-forecast:{zone}`,
`emaps:pb-latest:{zone}`. The legacy helper uses `emaps:latest:{zone}`.

**Fields populated:** `intensity_g_per_kwh`, `fossil_pct`,
`intensity_source` (one of `electricitymaps` / `fallback`),
`fetched_at`, `stale` (set when fallback path taken).

**Region scope:** every region in `regions.json` (zone via
`regions[code]["emaps"]`).

**Quirks:**
- Free tier doesn't expose `fossilFuelPercentage` in the forecast
  endpoint. When the per-hour `power-breakdown/forecast` fetch 401s,
  the adapter falls back to `power-breakdown/latest` and broadcasts the
  current-hour fossil share across the entire forecast horizon. Coarse
  but honest.
- 401 on the paid forecast endpoint is logged at INFO, not WARNING —
  expected on the free tier and would otherwise spam the demo run.
- Total carbon-intensity fetch failure → `intensity_g_per_kwh = 350.0`
  (European average), `fossil_pct = 40.0`, `intensity_source =
  "fallback"`, `stale = True`.
- The three sub-fetches are independent. Losing the breakdown does not
  poison the carbon-intensity number.
- The fossil share is computed from `powerProductionBreakdown` if
  present, else `powerConsumptionBreakdown`. Fossil = `coal + gas + oil
  + unknown`.

**Conflict resolution:** runs first in the carbon-intensity ordering.
Later government adapters (UK CI, Energinet, RTE éCO2mix, EIA, CAISO,
Statnett) override per region.

---

### uk_carbon_intensity — [`api/adapters/uk_carbon_intensity.py`](../api/adapters/uk_carbon_intensity.py)

**Class:** `UKCarbonIntensityAdapter`

**Endpoint used:**
- `GET https://api.carbonintensity.org.uk/intensity/{from_iso}/{to_iso}`

**Auth:** none (CC-BY 4.0, public).

**Cache:** TTL 1800s. Key: `uk_ci:gb:{now_floor_hour_iso}` — the cache
key includes the current floor-hour so the cache rolls naturally as time
advances.

**Fields populated** (only when `slot.region == "GB"`):
- `intensity_g_per_kwh` ← NESO's `actual` if present, else `forecast`
- `intensity_source = "uk_carbon_intensity"`
- `gb_intensity_index` ← NESO's qualitative bucket: `very low | low |
  moderate | high | very high`
- `fossil_pct = 0.0` (forced — UK CI doesn't expose mix shares; zero
  keeps the marginal estimator on the grid-average path)
- `fetched_at`
- `stale = True` when the fetch fails AND no upstream adapter wrote a
  non-zero `intensity_g_per_kwh`

**Region scope:** GB only. Adapter returns slots unchanged when no GB
slot is in the batch.

**Quirks:**
- Granularity is 30-minute settlement periods. The hour-floor key
  prefers the on-the-hour entry; the half-past entry is used only when
  HH:00 is missing.
- `actual` wins over `forecast` per half-hour entry whenever both are
  present.
- The 48-hour fetch window is built off the current floor-hour every
  call, so the cache rotates roughly every hour.

**Conflict resolution:** runs after ElectricityMaps and overrides EMaps's
free-tier locked value for GB. Energinet/RTE/CAISO etc. don't touch GB.

---

### energinet — [`api/adapters/energinet.py`](../api/adapters/energinet.py)

**Class:** `EnerginetAdapter`

**Endpoints used:**
- `GET https://api.energidataservice.dk/dataset/CO2EmisProg` (forecast,
  next 48h)
- `GET https://api.energidataservice.dk/dataset/CO2Emis` (actual, past
  ~24h)

**Auth:** none (open data, CC-BY 4.0).

**Cache:** TTL 1800s. Keys: `energinet:co2:{price_area}:forecast`,
`energinet:co2:{price_area}:actual`.

**Fields populated** (only when `slot.region == "DK1"`):
- `intensity_g_per_kwh`
- `intensity_source = "energinet"`
- `fetched_at`

**Region scope:** DK1 only. The price-area map is `{"DK1": "DK1"}`. DK2
isn't shipped in `regions.json`, so it's not handled.

**Quirks:**
- Both endpoints are 5-minute granularity. The adapter floors each
  sample to its UTC hour and averages within that hour.
- For each slot the adapter prefers the actual reading on past hours,
  the forecast reading on future hours.
- Energinet returns timestamps in `Minutes5UTC` (naive ISO, UTC by
  contract). The parser strips a trailing `Z` if present and treats
  no-tz as UTC.
- Energinet OVERRIDES ElectricityMaps for DK1: EMaps free-tier returns
  the conservative 350 g/kWh constant for any zone other than the one
  the token is bound to, which makes Denmark look unrealistically dirty
  on windy nights.

**Conflict resolution:** runs after ElectricityMaps and UK CI. For DK1
slots, this is the canonical source.

---

### energy_charts — [`api/adapters/energy_charts.py`](../api/adapters/energy_charts.py)

**Class:** `EnergyChartsAdapter`

**Endpoint used:**
- `GET https://api.energy-charts.info/price?bzn={zone}&start=&end=`

**Auth:** none (Fraunhofer ISE public republisher).

**Cache:** TTL 3600s. Key: `energycharts:{bzn}`.

**Fields populated:**
- `day_ahead_price_eur_per_mwh`
- `is_negative_price = price < 0`
- `is_low_price = price < 5.0`

**Region scope:** five EU bidding zones — `DE → DE-LU`, `DK1 → DK1`,
`ES → ES`, `FR → FR`, `RO → RO`. No GB zone (paid market, not
republished).

**Quirks:**
- API granularity is 15-minute. Adapter keeps only on-the-hour samples
  (matches day-ahead clearing-price convention).
- `_FORECAST_HOURS = 48`.
- The DE bidding zone is `DE-LU` because Germany and Luxembourg share
  one zone.

**Conflict resolution:** runs first among price sources. ENTSO-E prices
runs after and overrides per slot when `ENTSOE_TOKEN` is set; Elexon
overrides for GB.

---

### entsoe_prices — [`api/adapters/entsoe_prices.py`](../api/adapters/entsoe_prices.py)

**Class:** `ENTSOEPricesAdapter`

**Library:** [`entsoe-py`](https://pypi.org/project/entsoe-py/)
(`EntsoePandasClient`). Lazy-imported so the module loads even when the
package isn't installed.

**Endpoint used:** `query_day_ahead_prices(eic, start, end)` — wraps the
ENTSO-E Transparency Platform's day-ahead price endpoint, EIC-keyed.

**Auth:** `ENTSOE_TOKEN` env var. Without it the adapter raises
internally and the silent-skip catches it.

**Cache:** TTL 3600s. Key: `entsoe:prices:{eic}`. The pandas Series is
serialised to a list of `{datetime, price}` records via
`_series_to_records` to keep the cache JSON-clean.

**Fields populated:**
- `day_ahead_price_eur_per_mwh`
- `is_negative_price = price < 0`
- `is_low_price = price < 5.0`

**Region scope:** every region with a non-empty `entsoe_eic` in
`regions.json` — i.e. all 15 EU regions, none of the US ones.

**Quirks:**
- Uses pandas-native `.asof(ts)` lookup so a slot that falls between
  two published hours gets the most recent prior published price.
- Index timezone is normalised to UTC inside `_fetch_prices`.

**Conflict resolution:** runs after Energy-Charts and overrides it per
slot. Elexon BMRS overrides for GB.

---

### elexon_bmrs — [`api/adapters/elexon_bmrs.py`](../api/adapters/elexon_bmrs.py)

**Class:** `ElexonBMRSAdapter`

**Endpoint used:**
- `GET https://data.elexon.co.uk/bmrs/api/v1/balancing/settlement/system-prices/{settlementDate}`

**Auth:** none (BMRS Insights API, public).

**Cache:** TTL 1800s. Key: `elexon:bmrs:{settlement_date}`.

**Fields populated** (only when `slot.region == "GB"`):
- `system_price_eur_per_mwh` — average of `systemBuyPrice` and
  `systemSellPrice` (per row), converted from £/MWh
- `is_negative_price = price < 0`
- `is_low_price = price < 5.0`
- `day_ahead_price_eur_per_mwh` — only when still `0.0` (the GB zone
  has no Energy-Charts coverage, so this normally fills it)

**Region scope:** GB only.

**Quirks:**
- Granularity is 30-minute settlement periods. Adapter keeps only the
  on-the-hour entries (where `dt.minute == 0` after parsing — settlement
  periods 1, 3, 5, ... land on HH:00 UK local; UK DST flips by whole
  hours so UTC alignment is preserved).
- **Currency conversion:** `_GBP_TO_EUR = 1.17` is hardcoded. This is a
  documented assumption — the optimizer's negative-price decision
  depends on the sign and rough magnitude, not on a precise EUR
  amount. Refresh manually if £/€ drifts >5%.
- Settled-only: there is no forecast feed. The adapter fetches yesterday
  / today / tomorrow so any settled hour is filled; future hours stay
  `None` until BMRS publishes that period.
- If both `systemSellPrice` and `systemBuyPrice` are absent, the row is
  skipped; if only one is present, that one is used directly.

**Conflict resolution:** runs after ENTSO-E prices. Sets `system_price`
unconditionally; only fills `day_ahead_price` when no prior adapter wrote
a value (Energy-Charts has no GB).

---

### entsoe_generation — [`api/adapters/entsoe_generation.py`](../api/adapters/entsoe_generation.py)

**Class:** `ENTSOEGenerationAdapter`

**Library:** `entsoe-py` (`EntsoePandasClient.query_generation`). Lazy
import.

**Auth:** `ENTSOE_TOKEN` env var.

**Cache:** TTL 3600s. Key: `entsoe:gen:{eic}`. The pandas DataFrame is
serialised via `_df_to_records` (multi-index columns are flattened by
summing within `level 0`).

**Fields populated:**
- `wind_mw` (sum of `Wind Onshore` + `Wind Offshore`)
- `solar_mw` (`Solar`)
- `nuclear_mw` (`Nuclear`)
- `fossil_mw` (sum of `Fossil Gas`, `Fossil Hard coal`,
  `Fossil Brown coal/Lignite`, `Fossil Oil`, `Fossil Oil shale`,
  `Fossil Peat`)
- `total_generation_mw` — sum of every non-NaN column in the row

**Region scope:** every region with a non-empty `entsoe_eic` —
all 15 EU regions.

**Quirks:**
- `df.asof(ts)` is the per-slot lookup; index is UTC-normalised at fetch.
- Multi-index columns from ENTSO-E are flattened with
  `df.groupby(level=0, axis=1).sum()` so the cache holds plain JSON.
- Always overwrites — no "don't clobber" check. Other generation-mix
  adapters (SMARD, REE, RTE) run after.

**Conflict resolution:** runs first among generation-mix adapters. RTE
overrides for FR (always); REE only fills when ENTSO-E left fields at
zero; SMARD writes a different field (`subregion_intensity`).

---

### smard — [`api/adapters/smard.py`](../api/adapters/smard.py)

**Class:** `SMARDAdapter`

**Endpoints used:** two-step JSON API:
1. `GET https://www.smard.de/app/chart_data/{filter}/DE/index_{resolution}.json`
   — returns `{timestamps: [...]}`
2. `GET https://www.smard.de/app/chart_data/{filter}/{region}/{filter}_{region}_{resolution}_{ts}.json`
   — returns `{series: [[unix_ms, value], ...]}`

**Auth:** none (Bundesnetzagentur public data).

**Cache:** TTL 3600s. Key: `smard:{filter_id}:{resolution}:{timestamp_ms}`.
Note: only the *series* call is cached (the index call hits the network
each hydrate, but it's a tiny payload).

**Filter ID:** `4359` ("Realised generation, total, hourly, all-DE").
Documented as a fallback because the per-TSO filter IDs are unstable
across the SMARD catalogue.

**Fields populated** (only when `slot.region == "DE"`):
- `subregion_intensity` — a dict keyed by the four TSO control zone
  labels (`"50Hertz"`, `"Amprion"`, `"TenneT"`, `"TransnetBW"`), every
  zone broadcast the same all-DE value.

**Region scope:** DE only.

**Quirks:**
- The "intensity" name is misleading: values are MW of realised
  generation, not gCO2/kWh. Treat as a relative volume signal.
- Same all-DE value broadcast across all four zone labels (per
  filter-ID instability mentioned above). Every DE slot ends up with a
  populated dict and a stable key set.
- Falls back to the "latest hour" snapshot for slots whose hour isn't
  present in the series.

---

### ree_spain — [`api/adapters/ree_spain.py`](../api/adapters/ree_spain.py)

**Class:** `REEAdapter`

**Endpoint used:**
- `GET https://apidatos.ree.es/en/datos/generacion/estructura-generacion`
  — query string carries `start_date`, `end_date`, `time_trunc`,
  `geo_limit=peninsular`, `geo_ids=8741`.

**Auth:** none.

**Cache:** TTL 3600s. Key:
`ree:gen:peninsular:{time_trunc}:{date_key}` (date_key is today's UTC
date so the cache rolls).

**Fields populated** (only when `slot.region == "ES"` AND existing
field is `0.0`):
- `wind_mw` (`Wind`)
- `solar_mw` (`Solar photovoltaic` + `Solar thermal`)
- `nuclear_mw` (`Nuclear`)
- `fossil_mw` (`Combined cycle` + `Coal` + `Diesel engines` +
  `Gas turbine` + `Steam turbine` + `Cogeneration`)
- `total_generation_mw` — sum across every technology REE returns

**Region scope:** ES only.

**Quirks:**
- REE's apidatos endpoint is famously flaky and frequently returns HTTP
  400 even for well-formed requests. Strategy: try `time_trunc=hour`
  first, on any error fall back to `time_trunc=day` (broadcast the
  daily value across every UTC hour of that day). If both fail, silent
  skip.
- The hourly-fetch failure is logged at INFO (expected and recoverable);
  the daily fallback failure is logged at WARNING.
- Sub-hour samples (REE sometimes returns 15-min granularity) are
  floored to the hour.
- Timestamps are CEST/CET — converted to UTC before bucketing.
- "Don't overwrite" — only fills fields that are still at the `0.0`
  default. ENTSO-E generation runs first, so when ENTSO-E succeeded,
  REE is a no-op for ES.

---

### rte_eco2mix — [`api/adapters/rte_france.py`](../api/adapters/rte_france.py)

**Class:** `RTEFranceAdapter`. `name = "rte_eco2mix"`.

**Endpoint used:**
- `GET https://odre.opendatasoft.com/api/explore/v2.1/catalog/datasets/eco2mix-national-tr/records`
  — paginated 100-records-per-page; the adapter pulls 2 pages = 200
  records (~50h at 15-min spacing).

**Auth:** none (CC-BY 2.0).

**Cache:** TTL 900s. Key: `rte_eco2mix:national`.

**Fields populated** (only when `slot.region == "FR"`):
- `intensity_g_per_kwh` ← `taux_co2` (always overwrites)
- `intensity_source = "rte_eco2mix"` (when intensity set)
- `wind_mw` ← `eolien` (or `eolien_terrestre + eolien_offshore`) — only
  if `0.0`
- `solar_mw` ← `solaire` — only if `0.0`
- `nuclear_mw` ← `nucleaire` — only if `0.0`
- `fossil_mw` ← `fioul + charbon + gaz` — only if `0.0`
- `total_generation_mw` ← sum of wind/solar/nuclear/fossil + hydraulique
  + bioenergies + pompage — only if `0.0`
- `fetched_at`

**Region scope:** FR only.

**Quirks:**
- 15-min granularity. Adapter keeps only on-the-hour entries (`dt.minute
  == 0 and dt.second == 0`).
- The dataset returns newest-first; the adapter `setdefault`s on the
  hour-key so the first (newest) row per hour wins.
- éCO2mix is the official French generation mix, refreshed every 15
  minutes. RTE owns the truth for France — when ENTSO-E and RTE both
  succeed, RTE wins on `intensity_g_per_kwh` (always) and is a no-op for
  the MW fields (already populated by ENTSO-E).
- Defensive numeric parsing via `_num()` — every column might be `None`
  in a row.

---

### eia — [`api/adapters/eia.py`](../api/adapters/eia.py)

**Class:** `EIAAdapter`

**Endpoints used:**
- `GET https://api.eia.gov/v2/electricity/rto/fuel-type-data/data/`
  — hourly fuel-type generation per Balancing Authority.
- `GET https://api.eia.gov/v2/electricity/rto/region-data/data/`
  — hourly demand per BA. Used as a sanity-check signal (data is fetched
  by `_fetch_demand` / `_get_demand` but the demand result is not
  actually consumed by `hydrate()` today).

**Auth:** `EIA_API_KEY` env var (free, instant signup at
eia.gov/opendata/register).

**Cache:** TTL 1800s. Keys: `eia:fuel-type:{BA}`, `eia:demand:{BA}`.

**Fields populated** (only when `regions[code]["eia_respondent"]` is
set — i.e. the five US BAs):
- `intensity_g_per_kwh` — fuel-mix × emission-factor weighting
- `intensity_source = "eia"`
- `fossil_pct`
- `wind_mw`, `solar_mw`, `nuclear_mw`, `fossil_mw` — only when the slot
  field is still `0.0`
- `total_generation_mw`
- `fetched_at`

**Fuel buckets and emission factors** (operational, eGRID national
averages, gCO2/kWh):

| Code | Bucket | EF |
|---|---|---|
| `COL` | fossil | 960.0 |
| `NG` | fossil | 440.0 |
| `OIL` | fossil | 720.0 |
| `NUC` | nuclear | 0.0 |
| `WND` | wind | 0.0 |
| `SUN` | solar | 0.0 |
| `WAT` | hydro | 0.0 |
| `OTH` | other | 600.0 |

**Region scope:** every US region (`US-CAL`, `US-TEX`, `US-NY`,
`US-MIDA`, `US-NW`).

**Quirks:**
- EIA hourly feed lags 1-3 hours. For future-hour slots and in-window
  gaps, the adapter broadcasts the most-recent observed mix forward —
  capped at `_FORECAST_BROADCAST_HOURS = 48` so very stale data isn't
  disguised as fresh.
- EIA can repeat (BA, fuel, period) rows during republishing — the
  parser keeps the largest absolute value (latest revision tends to be
  largest).
- `_LOOKBACK_HOURS = 24`.
- Period parsing handles both `YYYY-MM-DDTHH` (13-char) and full ISO
  forms.

**Conflict resolution:** CAISO runs after and only fills US-CAL slots
when EIA didn't write `intensity_source = "eia"`. Climate TRACE runs
after but writes a different field.

---

### caiso — [`api/adapters/caiso.py`](../api/adapters/caiso.py)

**Class:** `CAISOAdapter`

**Endpoint used:**
- `GET https://www.caiso.com/outlook/current/fuelsource.csv` — public
  "Today's Outlook" CSV at 5-minute resolution. Columns: `Time, Solar,
  Wind, Geothermal, Biomass, Biogas, Small hydro, Coal, Nuclear,
  Natural Gas, Large Hydro, Batteries, Imports, Other`.

**Auth:** none.

**Cache:** TTL 600s. Key: `caiso:outlook:fuelsource`.

**Fields populated** (only when `slot.region == "US-CAL"`):
- `intensity_g_per_kwh` — only when `intensity_source != "eia"`
- `intensity_source = "caiso"` — only when `intensity_source != "eia"`
- `fossil_pct` — only when `intensity_source != "eia"`
- `wind_mw`, `solar_mw`, `nuclear_mw`, `fossil_mw` — only when slot
  field is `0.0`
- `total_generation_mw` — only when slot field is `0.0`
- `fetched_at` — only on the carbon-write path

**Fuel-bucket emission factors** (gCO2/kWh):

| Bucket | EF |
|---|---|
| fossil | 500.0 (NG-dominant in CA) |
| nuclear | 0.0 |
| wind | 0.0 |
| solar | 0.0 |
| hydro | 0.0 |
| other | 400.0 (imports + biomass + geothermal) |

**Region scope:** US-CAL only.

**Quirks:**
- CAISO publishes timestamps in Pacific time (PT) without an offset —
  the parser anchors to current PT-local day, snaps to whichever date
  is closer to "now" (handles the UTC/PT day-boundary crossing), and
  converts to UTC.
- `Imports` and `Batteries` columns can be negative (export). The
  adapter takes absolute values for the renewable-share calculation.
- Bucket-EF intentionally matches `eia.py`'s buckets so the optimizer's
  US sort is consistent regardless of which adapter populated each
  region.
- `Small hydro` and `Large Hydro` both bucket to `hydro` (EF 0).
- 5-minute rows are bucketed to UTC hours and averaged within each
  hour.
- For slots whose hour isn't covered by the CSV, the adapter broadcasts
  the latest observed hour forward.

**Conflict resolution:** runs after EIA. Skips the carbon-write path for
US-CAL slots that already have `intensity_source = "eia"`. Always tries
to fill MW fields (gated on each individually being `0.0`).

---

### statnett — [`api/adapters/statnett.py`](../api/adapters/statnett.py)

**Class:** `StatnettAdapter`

**Endpoint used:**
- `GET https://driftsdata.statnett.no/restapi/ProductionConsumption/GetData`
  — past ~7 days of national totals at daily resolution.

**Auth:** none.

**Cache:** TTL 1800s. Key: `statnett:national:daily`.

**Fields populated** (only when `slot.region == "NO2"`):
- `intensity_g_per_kwh = 35.0` — Norwegian national-average operational
  intensity. Only set when `intensity_source in ("pending", "fallback")`
  OR existing intensity is `<= 0.0`.
- `intensity_source = "statnett"`
- `total_generation_mw` — derived from `(latest_day_mwh / 24) * 0.30`
  where `0.30` is NO2's typical share of national production. Only
  written when the slot field is `0.0`.
- `fetched_at`

**Region scope:** NO2 only (`_REGIONS_HANDLED = {"NO2"}`).

**Quirks:**
- Statnett's per-zone real-time endpoints have been restricted (every
  documented per-zone path now returns `Content-Length: 0`). The
  national daily aggregate is the only shape still publicly serving
  JSON. The 35 g/kWh constant is the operative output.
- 35 g/kWh is consistent with NVE's published 2024 figure for NO
  (~93% hydro, ~5% wind). It's a substantial upgrade over the EMaps
  free-tier 350 g/kWh fallback.
- `_NO2_SHARE_OF_NATIONAL = 0.30` is sourced from Statnett's annual
  zonal capacity report.

---

### climate_trace — [`api/adapters/climate_trace.py`](../api/adapters/climate_trace.py)

**Class:** `ClimateTRACEAdapter`

**Endpoint used:**
- `GET https://api.climatetrace.org/v6/country/emissions/{iso3}`

**Auth:** none.

**Cache:** TTL 86400s (1 day). Key:
`climate_trace:{iso3}:electricity`.

**Fields populated:** `regional_emissions_inventory_mt` (megatonnes
CO2e/year, electricity-generation sector only).

**Region scope:** every region in `_REGION_TO_ISO3` — all 15 EU plus all
5 US (every US region maps to `USA`, sharing the national total).

**Quirks:**
- Static annual context. Does not change hour-to-hour. NOT used for
  scheduling — only narrated by the LLM agent ("Spain emits ~50 Mt
  CO2e/year from electricity").
- The v6 payload shape has wobbled between releases. The adapter walks
  the response defensively: handles list-shaped, dict-with-`data`,
  dict-with-iso3-key, single-dict-record forms.
- Sector filter accepts any of `electricity-generation`, `electricity`,
  or `power` (case-insensitive).
- Emission value column accepts any of `emissions`, `co2e_100yr`,
  `co2e`, `value` (first one present wins).
- Reports tonnes; the adapter divides by 1,000,000 to convert to Mt.
- Filters to the most recent year present so an old year isn't summed
  alongside a newer one.

---

### aws_spot — [`api/adapters/aws_spot.py`](../api/adapters/aws_spot.py)

**Class:** `AWSSpotAdapter`

**Library:** `boto3` (`ec2.describe_spot_price_history`). Lazy
imported — `ImportError` is treated as silent-skip.

**Auth:** standard AWS credentials chain (env vars, `~/.aws/credentials`,
EC2 instance role, etc.). When neither boto3 is installed nor creds are
configured, every call returns `None`.

**Cache:** TTL 900s. Key: `awsspot:{aws_region}:m5.large`.

**Instance type:** `m5.large` — fixed.

**Fields populated:**
- `spot_price_usd_per_hour` — average spot price across the past 1h of
  history
- `spot_capacity_signal` ∈ [0, 1] — `min(1, max(0, price /
  REFERENCE_PRICE[aws_region]))`. Lower = more idle capacity = good for
  scheduling there without displacement.

**Reference prices** (USD/h, hardcoded 7-day medians per AWS region):
- `eu-central-1`: 0.040
- `eu-north-1`: 0.035
- `eu-south-2`: 0.038
- `eu-west-3`: 0.042
- Default for any other region: 0.04

**Region scope:** every region with a non-empty `aws_region` in
`regions.json` — i.e. all 20 regions, but the reference table only
covers four EU regions, so other regions use the 0.04 default.

**Quirks:**
- Documented as a *soft* signal on the trade-offs slide. Spot price as
  a capacity proxy is indirect; the optimizer treats it as a tiebreaker.
- Fetch window is the past 1 hour, capped at 20 results.
- ImportError on `import boto3` is logged at INFO (expected on
  no-creds machines).

---

### aws_pricing_bulk — [`api/adapters/aws_pricing_bulk.py`](../api/adapters/aws_pricing_bulk.py)

**Class:** `AWSPricingBulkAdapter`

**Endpoint used:**
- `GET https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonEC2/current/{region}/index.json`
  — anonymous EC2 price list (per-region; the global one is ~1 GB and is
  never touched).

**Auth:** none — anonymous.

**Cache:** TTL 86400s. Key: `aws_pricing:ec2:{aws_region}:m5large`.

**Filter:** SKUs matching `productFamily="Compute Instance"`,
`instanceType="m5.large"`, `operatingSystem="Linux"`, `tenancy="Shared"`,
`preInstalledSw="NA"`. The adapter walks `OnDemand → priceDimensions →
pricePerUnit.USD` and takes the minimum positive value.

**Fields populated:**
- `spot_price_usd_per_hour` — only when the slot's existing value is
  `None` (so the boto3 spot adapter wins when present).
- `spot_capacity_signal = 1.0` (neutral — no multi-region baseline for
  on-demand, don't invent one).

**Region scope:** every region with `aws_region` set.

**Quirks:**
- This feed publishes on-demand pricing. Live spot prices live in a
  separate stream that is not anonymously accessible. On-demand is fine
  here as a stable per-region price signal for ranking.
- Per-slot hydration is wrapped in its own try/except so a single
  unparseable region doesn't break the whole batch.
- AWS Spot runs first; this adapter is the no-credentials backstop.

---

### azure_retail — [`api/adapters/azure_retail.py`](../api/adapters/azure_retail.py)

**Class:** `AzureRetailAdapter`

**Endpoint used:**
- `GET https://prices.azure.com/api/retail/prices` — public Azure
  Retail Prices API.

**Auth:** none.

**Cache:** TTL 3600s. Key: `azureretail:{azure_region}:Standard_D2s_v3`.

**Filter:** OData `$filter`:
```
serviceName eq 'Virtual Machines' and
armRegionName eq '{azure_region}' and
armSkuName eq 'Standard_D2s_v3' and
contains(meterName, 'Spot')
```

**Fields populated:**
- `spot_price_usd_per_hour` — only when the slot's existing value is
  `None`. Picks the minimum unit price across all matching rows
  (multiple rows per SKU are common — one per OS / region availability).
- `spot_capacity_signal = 1.0` (neutral — no multi-region baseline).

**Region scope:** every region with `azure_region` set.

**Quirks:**
- The retail API returns `priceType: null` for many spot entries, so
  the filter does NOT include `priceType eq 'Consumption'` — that would
  exclude valid entries.
- `Standard_D2s_v3` is the cross-cloud peer of `m5.large`.

---

### gcp_pricing — [`api/adapters/gcp_pricing.py`](../api/adapters/gcp_pricing.py)

**Class:** `GCPPricingAdapter`

**Endpoint used:**
- `GET https://cloudbilling.googleapis.com/v1/services/{compute_service_id}/skus`
  — Cloud Billing Catalog. Service ID is the well-known constant
  `6F81-5844-456A` (Compute Engine).

**Auth:** `GCP_API_KEY` env var (free Google Cloud Console API key).

**Cache:** TTL 86400s. Key: `gcp:n1std2:{gcp_region}`.

**Fields populated:** `gcp_price_usd_per_hour`.

**Region scope:** regions whose `aws_region` maps to a GCP region via
`_AWS_TO_GCP_REGION`:

| AWS region | GCP region |
|---|---|
| `eu-central-1` | `europe-west3` (Frankfurt) |
| `eu-north-1` | `europe-north1` (Finland) |
| `eu-south-2` | `europe-southwest1` (Madrid) |
| `eu-west-3` | `europe-west9` (Paris) |
| `eu-west-2` | `europe-west2` (London) |

**Quirks:**
- `n1-standard-2` is the rough peer to `m5.large` / `Standard_D2s_v3`
  (2 vCPU / 7.5 GB RAM).
- The catalog publishes "predefined instance core" SKUs and "predefined
  instance ram" SKUs separately. The adapter sums:
  `core_price * 2 + ram_price * 7.5`.
- Filters out preemptible / spot / commitment / sole-tenant / custom
  SKUs by description substring match.
- Pricing units come as `{units, nanos}`; converted via
  `units + nanos * 1e-9`.
- `usageUnit == "s"` (per-second) is converted by ×3600 to hourly.
- Pages through SKUs (5000/page) until `nextPageToken` is empty.
- Per-slot block wrapped in its own try/except.

---

### hetzner — [`api/adapters/hetzner.py`](../api/adapters/hetzner.py)

**Class:** `HetznerAdapter`

**Endpoint used:**
- `GET https://api.hetzner.cloud/v1/server_types` — single call returns
  every server type with full per-location pricing.

**Auth:** `HETZNER_API_TOKEN` env var (Bearer token).

**Cache:** TTL 86400s. Key: `hetzner:server_types`.

**Target server type:** `cx32` (4 vCPU / 8 GB RAM).

**Fields populated:** `hetzner_price_eur_per_hour` — `price_hourly.gross`
(EUR, includes Hetzner VAT — gross is the consumer-facing sticker
price).

**Region scope** via `_REGION_TO_HETZNER_LOC`:

| Region | Hetzner location |
|---|---|
| `DE` | `fsn1` (Falkenstein) |
| `DK1` | `hel1` (Helsinki — closest northern DC) |
| `ES` | `fsn1` (no Iberian DC) |
| `RO` | `fsn1` |
| `FR` | `fsn1` (no FR DC) |
| `GB` | `fsn1` (no UK DC) |

Other regions silently get no Hetzner price.

**Quirks:**
- One HTTP call covers every region, which is why the cache stores the
  entire payload and the adapter does in-memory filtering per location.
- Per-location price extraction wrapped in try/except (`loc_prices`
  cache so each location is parsed at most once per hydrate call).
- `gross` (incl. VAT) intentionally — matches the published sticker
  price.

---

### vast_ai — [`api/adapters/vast_ai.py`](../api/adapters/vast_ai.py)

**Class:** `VastAIAdapter`

**Endpoint used:**
- `GET https://console.vast.ai/api/v0/bundles/?q={json_query}` — bulk
  search of live offers. Query filters for verified, rentable RTX 4090
  listings in EU countries (`DE`, `FR`, `ES`, `RO`, `DK`, `GB`),
  ordered by `dph_total` ascending.

**Auth:** `VAST_AI_API_KEY` env var (Bearer).

**Cache:** TTL 900s. Key: `vast_ai:rtx4090:eu`.

**Fields populated:**
- `gpu_spot_price_usd_per_hour` ← `min(dph_total)` per geolocation
  country
- `gpu_provider = "vast_ai"`
- `gpu_model = "RTX 4090"`

Only writes when the slot's existing `gpu_spot_price_usd_per_hour` is
`None` OR the new price is strictly lower (cheapest-of-three wins).

**Region scope** via `_REGION_TO_COUNTRY` — maps `DE/DK1/ES/RO/FR/GB` to
ISO country codes. Other regions get nothing.

**Quirks:**
- Vast filters on `gpu_name="RTX_4090"` (underscored) but writes
  `gpu_model="RTX 4090"` (with space).
- Per-country minimum is what's stored.
- Runs first in the GPU triplet ordering. The minimum price wins; the
  three adapters' "only when cheaper" comparison is the cheapest-wins
  contract.

---

### runpod — [`api/adapters/runpod.py`](../api/adapters/runpod.py)

**Class:** `RunPodAdapter`

**Endpoint used:**
- `POST https://api.runpod.io/graphql` — GraphQL `gpuTypes` query,
  picking entries whose `displayName` contains `"RTX 4090"`.

**Auth:** `RUNPOD_API_KEY` env var (Bearer).

**Cache:** TTL 900s. Key: `runpod:rtx4090`.

**Fields populated:**
- `gpu_spot_price_usd_per_hour` ← `lowestPrice.minimumBidPrice`
  (cheapest across all matching gpu types)
- `gpu_provider = "runpod"`
- `gpu_model = "RTX 4090"`

Only writes when the slot's existing price is `None` or the new price
is strictly lower.

**Region scope:** every slot — RunPod's bulk query is region-agnostic
(no per-region pricing exposed in the public API). Same price
broadcast everywhere; documented limitation.

**Quirks:**
- Skips entries where `minimumBidPrice` is `None` or `<= 0`.
- Substring match on `"RTX 4090"` accepts decorated display names like
  `"RTX 4090 (RunPod Community)"`.

---

### lambda_labs — [`api/adapters/lambda_labs.py`](../api/adapters/lambda_labs.py)

**Class:** `LambdaLabsAdapter`

**Endpoint used:**
- `GET https://cloud.lambdalabs.com/api/v1/instance-types` — list of
  every Lambda instance type and its per-hour price.

**Auth:** `LAMBDA_LABS_API_KEY` env var. HTTP Basic auth with the API
key as the username and an empty password (`auth=(api_key, "")`).

**Cache:** TTL 86400s. Key: `lambda_labs:instance_types`.

**Fields populated:**
- `gpu_spot_price_usd_per_hour` ← `price_cents_per_hour / 100`
- `gpu_provider = "lambda_labs"`
- `gpu_model` — `"A10"` if the primary SKU is found, else `"A100"`

Only writes when the slot's existing price is `None` or the new price
is strictly lower.

**SKU selection:** primary `gpu_1x_a10` (closest free-tier-priced
single-GPU SKU). Falls back to `gpu_1x_a100_pcie` (recorded as
`gpu_model = "A100"`).

**Region scope:** every slot — Lambda Labs has no EU region in the
public listing. Price is uniform globally; documented limitation.

**Quirks:**
- Runs last in the GPU triplet, so it only wins when its price is the
  cheapest of the three.
- Same in-memory comparison gating as Vast and RunPod.

---

### open_meteo — [`api/adapters/weather.py`](../api/adapters/weather.py)

**Class:** `OpenMeteoAdapter`. `name = "open_meteo"`.

**Endpoint used:**
- `GET https://api.open-meteo.com/v1/forecast?latitude=...&longitude=...&hourly=wind_speed_10m,cloud_cover&wind_speed_unit=ms&forecast_days=3&timezone=UTC`

**Auth:** none.

**Cache:** TTL 3600s. Key: `openmeteo:{region}`.

**Fields populated** (always overwrites — primary source):
- `wind_speed_ms` — Open-Meteo returns m/s directly per the `unit_type`
  param.
- `cloud_cover_pct`
- `weather_narrative` — comma-joined from a tiny rule-set:
  `"strong wind"` if `wind_ms > 8.0`, `"clear sky during daylight"` if
  `cloud_pct < 30` and `8 <= hour_utc <= 18`.

Note: this adapter does not write `weather_source`. The backups do.

**Region scope:** every region in `regions.json` (lat/lng).

**Quirks:**
- Open-Meteo returns `wind` and `cloud` as parallel arrays indexed by
  `hourly.time`; the adapter looks up the slot's hour by string match
  (`"YYYY-MM-DDTHH:00"`).
- If a value is `None` in the response, the slot's field is set to
  `None`.

---

### visual_crossing — [`api/adapters/visual_crossing.py`](../api/adapters/visual_crossing.py)

**Class:** `VisualCrossingAdapter`

**Endpoint used:**
- `GET https://weather.visualcrossing.com/.../timeline/{lat},{lng}/next3days?key=...&unitGroup=metric&include=hours&elements=datetime,windspeed,cloudcover,solarradiation,solarenergy`

**Auth:** `VISUALCROSSING_API_KEY` env var.

**Cache:** TTL 3600s. Key: `visual_crossing:{region}`.

**Fields populated** (only when the slot field is currently `None` /
empty):
- `wind_speed_ms` — Visual Crossing returns km/h with `unitGroup=metric`,
  the adapter divides by 3.6 to convert to m/s.
- `cloud_cover_pct`
- `solar_ghi_w_m2` ← `solarradiation` (Open-Meteo's free tier doesn't
  always provide this; Visual Crossing does).
- `weather_source = "visual_crossing"` (only when filled at least one
  field AND `weather_source` was empty).
- `weather_narrative` (same rule-set as Open-Meteo, only when the slot
  narrative is empty).

**Region scope:** every region.

**Quirks:**
- Hourly granularity. Lookup by `datetimeEpoch`-floor (epoch seconds,
  hour-floored).
- The whole `hydrate` body is wrapped in a top-level try/except — even
  the per-slot loop — so a malformed payload can't poison the run.

---

### openweathermap — [`api/adapters/openweathermap.py`](../api/adapters/openweathermap.py)

**Class:** `OpenWeatherMapAdapter`

**Endpoint used:**
- `GET https://api.openweathermap.org/data/2.5/forecast?lat=&lon=&appid=&units=metric`
  — free 5-day / 3-hour forecast.

**Auth:** `OPENWEATHERMAP_API_KEY` env var.

**Cache:** TTL 3600s. Key: `openweathermap:{region}`.

**Fields populated** (only when the slot field is currently `None` /
empty):
- `wind_speed_ms` ← `wind.speed` (units=metric → m/s by default)
- `cloud_cover_pct` ← `clouds.all`
- `weather_source = "openweathermap"`
- `weather_narrative` (same rule-set, only when slot is empty)

NO solar irradiance — the OneCall 3.0 endpoint that exposes it is
paywalled.

**Region scope:** every region.

**Quirks:**
- 3-hour spacing on the free tier. The indexer maps every hour-floor
  epoch in `[entry.dt, entry.dt+3h)` to the same entry, so all three
  hours covered by one entry get the same wind/cloud values.
- Top-level try/except around the per-slot loop.

---

### tomorrow_io — [`api/adapters/tomorrowio.py`](../api/adapters/tomorrowio.py)

**Class:** `TomorrowIOAdapter`. `name = "tomorrow_io"`.

**Endpoint used:**
- `GET https://api.tomorrow.io/v4/timelines?location=...&fields=windSpeed,cloudCover&timesteps=1h&units=metric&apikey=...`

**Auth:** `TOMORROWIO_API_KEY` env var (query-string `apikey=`).

**Cache:** TTL 3600s. Key: `tomorrowio:{region}`.

**Fields populated** (only when the slot field is currently `None` /
empty):
- `wind_speed_ms` ← `values.windSpeed` (m/s with units=metric)
- `cloud_cover_pct` ← `values.cloudCover`
- `weather_source = "tomorrow_io"`
- `weather_narrative` (same rule-set, only when slot is empty)

NO solar — paywalled on the free tier.

**Region scope:** every region.

**Quirks:**
- Hourly granularity. Lookup key is a 'YYYY-MM-DDTHH' UTC string built
  off `interval.startTime`.
- Trailing `Z` normalisation in `_parse_iso_hour` is documented for
  pre-3.11 envs that don't accept `Z` in `fromisoformat`.
- Top-level try/except around the per-slot loop.

---

### nasa_power — [`api/adapters/nasa_power.py`](../api/adapters/nasa_power.py)

**Class:** `NASAPowerAdapter`

**Endpoint used:**
- `GET https://power.larc.nasa.gov/api/temporal/hourly/point?parameters=ALLSKY_SFC_SW_DWN,WS10M,CLOUD_AMT&start=...&end=...&latitude=...&longitude=...&community=RE&format=JSON`

**Auth:** none.

**Cache:** TTL 86400s. Key: `nasa_power:{region}:hourly`.

**Fields populated** (only when the slot field is currently `None`):
- `solar_ghi_w_m2` ← `ALLSKY_SFC_SW_DWN` (W/m², shortwave global
  horizontal irradiance)
- `wind_speed_ms` ← `WS10M` (m/s at 10m)
- `cloud_cover_pct` ← `CLOUD_AMT` (%)
- `weather_source = "nasa_power"` — only when the slot's
  `weather_source` was empty AND at least one field was filled.

**Region scope:** every region in `regions.json`.

**Quirks:**
- NASA POWER is historical-only and lags real-time by a few days.
  Strategy:
  - Fetch the past 7 days of hourly data per region.
  - For slots in that historical window: use the actual observed value.
  - For future slots: look up the same hour-of-day from the past 7
    days and use the *median* across those seven samples (a
    "climatological backup"). The agent narrates this as "typical for
    this hour-of-day in this region".
- **Sentinel handling:** NASA POWER flags missing samples as `-999.0`.
  The `_is_real` helper rejects that value in both the historical
  lookup and the median computation.
- Hour key format is `YYYYMMDDHH` (matches NASA POWER's native key
  format, no separators).
- Runs last in the weather chain, so it only fills slots where every
  prior weather adapter (Open-Meteo, Visual Crossing, OpenWeatherMap,
  Tomorrow.io) failed to populate a given field — exactly the
  tail-fallback role.

---

## Extending the pipeline

Step-by-step recipe for adding a new adapter. The full development
guide is in [`development.md`](./development.md); this is the
abbreviated version that captures the integration points.

1. **Create the module** under `api/adapters/`. Name it after the
   data source: `api/adapters/foo.py`. Follow the existing layout —
   module docstring with endpoints + auth + fields populated up top,
   constants, helpers, an async `_fetch`, an async `_get_*` wrapping
   `cache.cached_fetch`, and a class with `name`, `__init__(regions_map)`,
   and `async def hydrate(slots)`.
2. **Pick the fields you own.** Read [`contracts.md`](./contracts.md)
   for the full `CandidateSlot` field list. If you need a brand-new
   field, that's a contract change — coordinate it before writing the
   adapter.
3. **Decide the conflict rule.** Always overwrite, "only if 0/None",
   "only when cheaper", or "only when matching prior `intensity_source`"
   — pick one and document it in the module docstring.
4. **Wrap every external call in `cache.cached_fetch`.** Pick a stable,
   collision-free cache key. Pick a TTL that matches the upstream
   refresh cadence.
5. **Wire it into [`api/adapters/__init__.py::all_adapters()`](../api/adapters/__init__.py)
   in the right priority slot.** Re-read the [hydration order](#hydration-order)
   section above and confirm that running before/after the right
   neighbours produces the override behaviour you want.

Then add a unit test under `tests/` that:

- Verifies `hydrate(slots)` is a no-op when the env var is missing.
- Verifies the field-set you own is populated when given a stub HTTP
  response.
- Verifies the conflict rule — feed it a slot that already has the
  override field set and assert your adapter respected the rule.

The pre-warm script picks up the new adapter automatically because it
iterates `all_adapters()`.
