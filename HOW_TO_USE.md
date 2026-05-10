# GreenShift — how to use every API

> **🟢 Live demo:** [huggingface.co/spaces/Bogdan-ca/greenshift](https://huggingface.co/spaces/Bogdan-ca/greenshift)
> — deployed on Hugging Face Spaces. Skip the local setup if you just want
> to click around the dashboard.

Every API listed below is wired into the adapter pipeline. Each one is
**optional** — adapters silent-skip when their key is unset, so you can
run the demo with only the no-auth Tier-1 sources and still get full grid
+ price data for DE / FR / ES / DK1 / RO / GB.

Copy `.env.example` → `.env` and fill in only the keys you want to use.

## Quick start (zero keys, no signup)

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python scripts/init_db.py
python scripts/prewarm_cache.py     # exercises every adapter; reports coverage
uvicorn api.main:app --reload --port 8000
streamlit run dashboard/app.py --server.port 8501
```

With no keys at all, you still get **carbon intensity** (UK CI for GB,
Energinet for DK1, RTE éCO2mix for FR, CAISO for US-CAL, Statnett for NO2,
fallback constant for the rest), **prices** (Energy-Charts.info for the
EU zones, Elexon for GB), **weather** (Open-Meteo for every region),
**Azure cloud pricing**, and **AWS on-demand pricing**. The LLM falls
through to the templated explanation.

**Regions covered (`regions.json`):**

| Group | Regions |
|---|---|
| EU (no auth) | `DE`, `DK1`, `ES`, `FR`, `GB`, `RO`, `NL`, `BE`, `AT`, `PT`, `IT-NORD`, `PL`, `SE3`, `FI`, `NO2` |
| US (EIA key) | `US-CAL` (CAISO), `US-TEX` (ERCOT), `US-NY` (NYISO), `US-MIDA` (PJM), `US-NW` (BPA) |

`US-CAL` also works without an EIA key thanks to the no-auth CAISO
adapter; `NO2` keeps a hydro-floor intensity from Statnett even when
ElectricityMaps' forecast window doesn't reach it.

---

## Tier 1 — zero auth (always on)

### Energy-Charts.info — `api/adapters/energy_charts.py`
Day-ahead prices and `is_negative_price` flag for DE-LU / DK1 / ES / FR / RO.
- **Auth:** none. CORS enabled, ~97% uptime.
- **Smoke test:**
  ```bash
  curl "https://api.energy-charts.info/price?bzn=DE-LU&start=2026-05-08&end=2026-05-09"
  ```
- **Populates:** `day_ahead_price_eur_per_mwh`, `is_negative_price`, `is_low_price`.

### UK Carbon Intensity API (NESO) — `api/adapters/uk_carbon_intensity.py`
Half-hourly forecast + actual gCO₂/kWh for the GB zone.
- **Auth:** none. CC-BY 4.0.
- **Smoke test:**
  ```bash
  curl -H "Accept: application/json" https://api.carbonintensity.org.uk/intensity
  ```
- **Populates** (only for `region == "GB"`): `intensity_g_per_kwh`, `intensity_source`, `gb_intensity_index`.

### Open-Meteo — `api/adapters/weather.py`
Wind / cloud / solar irradiance for every region's lat-lng. Primary weather source.
- **Auth:** none. Limits: 600/min, 5k/hr, 10k/day, 300k/month (non-commercial).
- **Smoke test:**
  ```bash
  curl "https://api.open-meteo.com/v1/forecast?latitude=52.52&longitude=13.41&hourly=wind_speed_100m,shortwave_radiation,direct_normal_irradiance,cloud_cover&forecast_days=7"
  ```
- **Populates:** `wind_speed_ms`, `cloud_cover_pct`, `solar_ghi_w_m2`, `solar_dni_w_m2`, `weather_narrative`, `weather_source`.

### AWS bulk pricing JSON — `api/adapters/aws_pricing_bulk.py`
On-demand EC2 pricing per region. Anonymous CDN, no IAM.
- **Auth:** none.
- **Smoke test:**
  ```bash
  curl -s "https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonEC2/current/eu-central-1/index.json" | head -c 500
  ```
- **Populates:** `spot_price_usd_per_hour` (when boto3 hasn't already), `spot_capacity_signal`.

### Elexon BMRS Insights — `api/adapters/elexon_bmrs.py`
UK system buy/sell (imbalance) prices.
- **Auth:** none (the legacy keyed bmreports.com endpoints were switched off May 2024).
- **Smoke test:**
  ```bash
  curl "https://data.elexon.co.uk/bmrs/api/v1/balancing/settlement/system-prices/2026-05-09"
  ```
- **Populates** (GB only): `system_price_eur_per_mwh`, `is_negative_price` if price < 0.

### SMARD.de — `api/adapters/smard.py`
German subregion (50Hertz / Amprion / TenneT / TransnetBW) generation context.
- **Auth:** none. Bundesnetzagentur, CC-BY-4.0.
- **Smoke test:**
  ```bash
  curl "https://www.smard.de/app/chart_data/4359/DE/index_hour.json"
  ```
- **Populates** (DE only): `subregion_intensity` dict.

### Energinet — `api/adapters/energinet.py`
Danish state-owned TSO. **5-minute granularity actual + forecast CO₂ intensity** for DK1. Overrides the ElectricityMaps free-tier fallback (which returns 350 g/kWh constant for non-primary zones).
- **Auth:** none. CC-BY 4.0 via Energinet Open Data Service.
- **Smoke test:**
  ```bash
  curl 'https://api.energidataservice.dk/dataset/CO2EmisProg?filter={"PriceArea":["DK1"]}&limit=2'
  ```
- **Populates** (DK1 only): `intensity_g_per_kwh`, `intensity_source = "energinet"`. Forecast for future hours, actual for past hours.

### RTE éCO2mix (via ODRE) — `api/adapters/rte_france.py`
French state-owned TSO. 15-minute French national grid mix + CO₂ intensity, published via Open Data Réseaux-Énergies / opendatasoft.
- **Auth:** none. CC-BY 2.0.
- **Smoke test:**
  ```bash
  curl 'https://odre.opendatasoft.com/api/explore/v2.1/catalog/datasets/eco2mix-national-tr/records?limit=2&order_by=date_heure%20desc'
  ```
- **Populates** (FR only): `intensity_g_per_kwh` (from `taux_co2`), `intensity_source = "rte_eco2mix"`, `wind_mw`, `solar_mw`, `nuclear_mw`, `fossil_mw`, `total_generation_mw`. Real-time/historical only — no forecast (the éCO2mix product is built on settled measurements).

### REE Spain (Red Eléctrica) — `api/adapters/ree_spain.py`
Spanish state-owned TSO. Generation by technology for the peninsular system. The API is famously flaky and returns 400s frequently — the adapter falls through `time_trunc=hour` → `time_trunc=day` → silent-skip.
- **Auth:** none.
- **Smoke test:**
  ```bash
  curl 'https://apidatos.ree.es/en/datos/generacion/estructura-generacion?start_date=2026-05-08T00:00&end_date=2026-05-08T23:59&time_trunc=day&geo_limit=peninsular&geo_ids=8741'
  ```
- **Populates** (ES only): generation-mix MW fields. ENTSO-E generation wins on conflict (REE only fills when fields are still 0.0).

### NASA POWER — `api/adapters/nasa_power.py`
NASA Langley's global solar/meteorological reanalysis. Tail-fallback for weather: when Open-Meteo, Visual Crossing, OpenWeatherMap, and Tomorrow.io have all missed, NASA POWER fills with the **median across the past 7 days at the same hour-of-day** (climatological backup) for any future slot, or the actual hourly value for past slots.
- **Auth:** none.
- **Smoke test:**
  ```bash
  curl 'https://power.larc.nasa.gov/api/temporal/hourly/point?parameters=ALLSKY_SFC_SW_DWN,WS10M&start=20260501&end=20260502&latitude=52.52&longitude=13.40&community=RE&format=JSON'
  ```
- **Populates** (any region, only fields still empty): `solar_ghi_w_m2`, `wind_speed_ms`, `cloud_cover_pct`, `weather_source = "nasa_power"`. Note: returns -999 sentinel for unavailable hours; the adapter filters those.

### CAISO Today's Outlook — `api/adapters/caiso.py`
California ISO public 5-minute fuel-mix CSV. **No auth, no signup.** Used
as the no-auth backstop for `US-CAL` so California still gets real carbon
intensity even without an EIA key. Falls back to `intensity_source = "eia"`
when EIA has already populated the slot (EIA's BA-wide data wins).
- **Auth:** none.
- **Smoke test:**
  ```bash
  curl 'https://www.caiso.com/outlook/current/fuelsource.csv' | head -3
  ```
- **Populates** (US-CAL only): `intensity_g_per_kwh`, `intensity_source = "caiso"`, `wind_mw`, `solar_mw`, `nuclear_mw`, `fossil_mw`, `total_generation_mw`, `fossil_pct`. Carbon intensity computed as fuel-mix × eGRID emission factors.

### Statnett driftsdata — `api/adapters/statnett.py`
Norwegian state-owned TSO public daily aggregate. Provides a hydro-floor
intensity (35 g CO₂/kWh) for `NO2` so Norway doesn't fall back to the
default 350 g/kWh for hours beyond the ElectricityMaps forecast window.
- **Auth:** none.
- **Smoke test:**
  ```bash
  curl 'https://driftsdata.statnett.no/restapi/ProductionConsumption/GetData' | head -c 300
  ```
- **Populates** (NO2 only): `intensity_g_per_kwh = 35`, `intensity_source = "statnett"`, `total_generation_mw` from latest national daily MWh scaled to NO2's typical 30% share. Only fills when no real source has populated intensity.

### Climate TRACE — `api/adapters/climate_trace.py`
Static annual emissions inventory by country (electricity sector).
- **Auth:** none. Free, CC-BY 4.0.
- **Smoke test:**
  ```bash
  curl "https://api.climatetrace.org/v6/country/emissions/DEU"
  ```
- **Populates:** `regional_emissions_inventory_mt` — used only for the agent's narrative.

### Azure Retail Prices — `api/adapters/azure_retail.py`
Spot pricing for Standard_D2s_v3 across the six Azure regions used.
- **Auth:** none. Filter values are case-sensitive (`Virtual Machines`).
- **Smoke test:**
  ```bash
  curl "https://prices.azure.com/api/retail/prices?\$filter=serviceName%20eq%20'Virtual%20Machines'%20and%20armRegionName%20eq%20'germanywestcentral'%20and%20armSkuName%20eq%20'Standard_D2s_v3'%20and%20contains(meterName,%20'Spot')"
  ```
- **Populates:** `spot_price_usd_per_hour`, `spot_capacity_signal`.

---

## Tier 2 — instant signup (no card)

### ElectricityMaps — `api/adapters/carbon.py`
Reference numeric carbon intensity for one chosen EU zone.
- **Signup:** https://api-portal.electricitymaps.com/  (instant)
- **Free tier:** 50 RPH, locked to one zone (set `ELECTRICITYMAPS_TOKEN`, pick zone at signup).
- **Populates:** `intensity_g_per_kwh`, `fossil_pct`, `intensity_source`.

### EIA v2 — `api/adapters/eia.py`
US Department of Energy hourly Balancing Authority data. Covers all five
US regions in `regions.json` (CAISO, ERCOT, NYISO, PJM, BPA) — populates
hourly generation by fuel type, computes carbon intensity from a fuel-mix
× eGRID emission-factor weighting (coal ~960, gas ~440, oil ~720,
hydro/wind/solar/nuclear 0, "other" ~600 g CO₂/kWh).
- **Signup:** https://www.eia.gov/opendata/register.php  (instant by email)
- **Env:** `EIA_API_KEY`.
- **Smoke test:**
  ```bash
  curl "https://api.eia.gov/v2/electricity/rto/fuel-type-data/data/?api_key=$EIA_API_KEY&frequency=hourly&data[0]=value&facets[respondent][]=CISO&length=10"
  ```
- **Populates** (US-CAL / US-TEX / US-NY / US-MIDA / US-NW): `intensity_g_per_kwh`, `intensity_source = "eia"`, `fossil_pct`, `wind_mw`, `solar_mw`, `nuclear_mw`, `fossil_mw`, `total_generation_mw`. Future hours broadcast the latest observed mix forward (capped at 48h to avoid disguising stale data).

### Visual Crossing — `api/adapters/visual_crossing.py`
Weather backup with solar radiation. 1k records/day.
- **Signup:** https://www.visualcrossing.com/  (instant)
- **Env:** `VISUALCROSSING_API_KEY`.
- **Populates** (only fields not already filled by Open-Meteo): `wind_speed_ms`, `cloud_cover_pct`, `solar_ghi_w_m2`.

### OpenWeatherMap — `api/adapters/openweathermap.py`
Weather backup. 1M calls/month free tier (3-hour spacing on free).
- **Signup:** https://home.openweathermap.org/users/sign_up
- **Env:** `OPENWEATHERMAP_API_KEY`.
- **Populates:** `wind_speed_ms`, `cloud_cover_pct` (if still None).

### Tomorrow.io — `api/adapters/tomorrowio.py`
Weather backup. 500/day; solar paywalled.
- **Signup:** https://app.tomorrow.io/signup
- **Env:** `TOMORROWIO_API_KEY`.

### Vast.ai — `api/adapters/vast_ai.py`
GPU spot pricing (RTX 4090 default). EU offers only.
- **Signup:** https://cloud.vast.ai/  → Account → API Keys.
- **Env:** `VAST_AI_API_KEY` (Bearer).
- **Populates:** `gpu_spot_price_usd_per_hour`, `gpu_provider="vast_ai"`, `gpu_model`.

### RunPod — `api/adapters/runpod.py`
GPU spot pricing via GraphQL.
- **Signup:** https://www.runpod.io/console/user/settings
- **Env:** `RUNPOD_API_KEY` (Bearer).
- **Populates:** GPU fields if cheaper than Vast.

### Lambda Labs — `api/adapters/lambda_labs.py`
On-demand GPU pricing (no EU region — broadcast price).
- **Signup:** https://cloud.lambdalabs.com/api-keys
- **Env:** `LAMBDA_LABS_API_KEY` (HTTP basic, key as username).
- **Populates:** GPU fields if cheaper than Vast / RunPod.

### Hetzner Cloud — `api/adapters/hetzner.py`
EU-residency cloud pricing (cx32 default).
- **Signup:** https://console.hetzner.cloud/  → Project → Security → API Tokens.
- **Env:** `HETZNER_API_TOKEN` (Bearer).
- **Populates:** `hetzner_price_eur_per_hour`.

### GCP Cloud Billing Catalog — `api/adapters/gcp_pricing.py`
n1-standard-2 cross-cloud price triangulation.
- **Signup:** Google Cloud Console → APIs & Services → Credentials → Create API key. Enable the **Cloud Billing API**.
- **Env:** `GCP_API_KEY`.
- **Populates:** `gcp_price_usd_per_hour`.

---

## LLM provider chain — `api/agent.py`

The agent tries providers in this order; **the first one with a key set wins**.
On failure or malformed JSON, it falls through to the next. If every
provider fails, it returns the deterministic templated explanation.

| Order | Provider | Env vars | Signup | Free tier |
|---|---|---|---|---|
| 1 | Gemini | `GEMINI_API_KEY`, `GEMINI_MODEL` (default `gemini-2.5-flash-lite`) | https://aistudio.google.com/apikey | 15 RPM, 1k RPD, 250k TPM |
| 2 | Groq | `GROQ_API_KEY`, `GROQ_MODEL` (default `llama-3.3-70b-versatile`) | https://console.groq.com | 30 RPM, 14.4k RPD |
| 3 | Cerebras | `CEREBRAS_API_KEY`, `CEREBRAS_MODEL` (default `llama3.1-70b`) | https://cloud.cerebras.ai | 1M tokens/day |
| 4 | Mistral | `MISTRAL_API_KEY`, `MISTRAL_MODEL` (default `mistral-large-latest`) | https://console.mistral.ai | ~1 RPS, 1B tokens/month |
| 5 | OpenRouter | `OPENROUTER_API_KEY`, `OPENROUTER_MODEL` | https://openrouter.ai | 50 free RPD without credits |
| 6 | Cloudflare Workers AI | `CLOUDFLARE_AI_TOKEN`, `CLOUDFLARE_ACCOUNT_ID`, `CLOUDFLARE_AI_MODEL` | https://dash.cloudflare.com → AI | 10k Neurons/day |
| 7 | Cohere | `COHERE_API_KEY`, `COHERE_MODEL` (default `command-r-plus`) | https://dashboard.cohere.com/api-keys | 1k calls/month |
| 8 | OpenAI | `OPENAI_API_KEY`, `OPENAI_MODEL` (default `gpt-4o-mini`) | https://platform.openai.com | now requires $5 credit |
| 9 | Templated fallback | (none) | (none) | always available |

Recommended hackathon stack: set `GEMINI_API_KEY` as primary and `GROQ_API_KEY`
as secondary. That gets you ~15.4k explanations per day with sub-second
failover, no credit card anywhere.

---

## Live energy-map endpoint — `GET /live`

Real-time current-hour snapshot across every region. One request hydrates a
single `(region, current floor-hour)` slot per region through every adapter
and bundles the result. A 60-second in-memory cache absorbs dashboard
polling; per-adapter SQLite caches absorb longer horizons.

```bash
curl http://localhost:8000/live | jq
```

Response shape (truncated):

```json
{
  "fetched_at": "2026-05-09T17:03:45.788673+00:00",
  "regions": [
    {
      "region": "DE",
      "display_name": "Germany",
      "lat": 52.52, "lng": 13.40,
      "as_of": "2026-05-09T17:00:00+00:00",
      "intensity_g_per_kwh": 347.0,
      "intensity_source": "electricitymaps",
      "fossil_pct": 0.0,
      "day_ahead_price_eur_per_mwh": 126.94,
      "is_negative_price": false,
      "renewable_share_pct": 0.0,
      "wind_speed_ms": 2.06,
      "weather_source": "open_meteo",
      "spot_price_usd_per_hour": 0.0712
    },
    { "region": "DK1", "intensity_source": "energinet", "intensity_g_per_kwh": 174.2, ... },
    { "region": "FR", "intensity_source": "electricitymaps", "intensity_g_per_kwh": 22.0, ... },
    { "region": "GB", "intensity_source": "uk_carbon_intensity", "intensity_index": "moderate", ... }
  ]
}
```

Single-region projection:
```bash
curl http://localhost:8000/live/GB | jq
```

The shape is purpose-built for map renderers — `lat` / `lng` /
`display_name` are inline so a Leaflet / Mapbox / pydeck layer can read
the response directly without joining a region table. `renewable_share_pct`
is pre-computed for the color ramp; `intensity_index` (only set for GB)
gives you the categorical NESO grading.

`/live` honors `.env` automatically — `python-dotenv` is loaded at package
import, so any key set in `.env` (`ELECTRICITYMAPS_TOKEN`, etc.) takes
effect immediately. With no keys at all the endpoint still returns the
six regions, just with more `intensity_source: "fallback"` rows.

## How a request flows through the stack

1. `POST /jobs` with a `JobManifest`.
2. Orchestrator builds a `(region × hour)` candidate grid up to the deadline (capped at 240 slots).
3. Every adapter's `hydrate()` runs in priority order:

   ```
   ElectricityMaps
   UK Carbon Intensity (only mutates GB)
   Energinet (only mutates DK1)
   EnergyCharts (no-auth EU prices)
   ENTSOE Prices (override when token set)
   Elexon BMRS (only mutates GB)
   ENTSOE Generation
   SMARD (only mutates DE)
   REE Spain (only mutates ES)
   RTE éCO2mix (only mutates FR)
   EIA (US BAs: CAISO/ERCOT/NYISO/PJM/BPA, when EIA_API_KEY set)
   CAISO (US-CAL no-auth backstop)
   Statnett (NO2 hydro-floor backstop)
   Climate TRACE (static context)
   AWS Spot (boto3 path)
   AWS Pricing Bulk (anonymous CDN; only fills when boto3 didn't)
   Azure Retail
   GCP Pricing
   Hetzner
   Vast.ai
   RunPod
   Lambda Labs
   Open-Meteo (primary weather)
   Visual Crossing / OpenWeatherMap / Tomorrow.io (only fill when Open-Meteo didn't)
   NASA POWER (climatological tail-fallback for weather)
   ```

4. Optimizer picks the slot with the lowest `total_g`, subject to the chosen mode.
5. Budget guard checks the team allocation.
6. LLM agent narrates the trace (provider chain).
7. Decision is logged and returned.

Every adapter is independent. Any one can fail and the rest keep working.
This is the whole point of the adapter abstraction — the optimizer never
knows which sources produced which fields on a given slot.

---

## Operating notes

- Run `python scripts/prewarm_cache.py` ~30 min before the demo. The
  per-adapter coverage report tells you which sources are live; missing
  ones just print `(0/N populated)` rather than crashing.
- Cache lives in `greenshift.db` with per-adapter TTLs (carbon 1 h,
  prices 1 h, GPU 15 min, cloud bulk 24 h).
- Every external call is wrapped through `api/adapters/cache.py` —
  re-running the prewarm script is idempotent and free.
- Logging: the orchestrator logs `adapter X failed: …` at WARNING for
  every adapter exception; per-region 401s on free tiers are logged at
  INFO so the run isn't spammed.
- The legacy ENTSO-E adapters keep working when `ENTSOE_TOKEN` is set,
  but the no-auth path (Energy-Charts + UK CI + Elexon) reaches every
  zone listed in `regions.json` without it.

## Known free-tier limits (documented quirks, not bugs)

- **Elexon BMRS Insights is settled-only, not a forecast.** The
  `system-prices` and `MID` endpoints publish what the GB market
  actually cleared at, after each settlement period closes. Future
  slots in the candidate horizon will have `system_price_eur_per_mwh
  = None` until that hour settles. The adapter therefore covers
  `yesterday + today + tomorrow` so any slot whose hour has already
  cleared is filled, and demos targeting current/recent slots see
  full coverage. The forward-looking GB price feed (N2EX / APX) is
  paid; ENTSO-E (gated) is the only free forecast source.
- **Energy-Charts.info has no GB bidding zone.** GB price coverage
  comes through Elexon. EU zones (DE-LU / DK1 / ES / FR / RO) have
  full forecast coverage from Energy-Charts.
- **ElectricityMaps free-tier zone lock.** With `ELECTRICITYMAPS_TOKEN`
  set, only the zone you chose at signup gets data; the others fall
  back to a conservative 350 gCO₂/kWh constant. Pick DE for the
  default demo.
- **Climate TRACE v6 endpoint shape may shift.** The adapter parses
  defensively and silent-skips on shape changes. As of writing, the
  `/v6/country/emissions/{ISO3}` path 404s; the adapter handles this
  gracefully (logs a warning, leaves the field None). Refresh the
  parsing logic if Climate TRACE publishes a stable v7.
- **GPU/Hetzner/GCP adapters are no-ops without a key.** Set the
  corresponding env var and they populate; otherwise the optimizer
  treats the GPU/cloud price field as "signal unavailable".
