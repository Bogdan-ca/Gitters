# GreenShift — Multi-source API expansion plan

Goal: implement every zero-friction and instant-signup API from the brief
behind the existing GreenShift adapter abstraction, so the optimizer keeps
working when *any* single source disappears, and the LLM agent can fall
through a chain of free-tier providers.

## Architecture (unchanged contract)

Every adapter still implements:

```python
class Adapter(Protocol):
    name: str
    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]: ...
```

Adapters mutate `CandidateSlot` in place. They never call each other.
The optimizer never knows how many sources exist. New work fits this contract.

## Tier-1 (zero auth, must-have)

| API | File | Fields populated |
|---|---|---|
| Energy-Charts.info | `api/adapters/energy_charts.py` | `day_ahead_price_eur_per_mwh`, `is_negative_price`, `is_low_price` (already done) |
| UK Carbon Intensity (NESO) | `api/adapters/uk_carbon_intensity.py` | for `region == "GB"`: `intensity_g_per_kwh`, `intensity_source`, `gb_intensity_index` |
| Open-Meteo | `api/adapters/weather.py` | `wind_speed_ms`, `cloud_cover_pct`, plus new solar/irradiance fields (already done; extend) |
| AWS bulk pricing JSON | `api/adapters/aws_pricing_bulk.py` | `spot_price_usd_per_hour` — anonymous CDN, replaces boto3-only path |
| Elexon BMRS Insights | `api/adapters/elexon_bmrs.py` | `system_price_eur_per_mwh`, `is_negative_price` for GB |
| SMARD.de | `api/adapters/smard.py` | `subregion_intensity` for DE TSO zones (50Hertz / Amprion / TenneT / TransnetBW) |
| Climate TRACE | `api/adapters/climate_trace.py` | static-context only — `regional_emissions_inventory_mt` for narrative |

## Tier-2 (instant signup)

| API | File | Role |
|---|---|---|
| Electricity Maps | `api/adapters/carbon.py` (already done) | primary carbon intensity for non-GB EU zones |
| Visual Crossing | `api/adapters/visual_crossing.py` | weather backup with solar radiation |
| OpenWeatherMap | `api/adapters/openweathermap.py` | weather backup |
| Tomorrow.io | `api/adapters/tomorrowio.py` | weather backup |
| EIA v2 | `api/adapters/eia.py` | US grid context (for completeness — no live US zone in regions.json today) |
| GCP Cloud Billing Catalog | `api/adapters/gcp_pricing.py` | cloud price triangulation |
| Vast.ai | `api/adapters/vast_ai.py` | GPU spot pricing |
| RunPod | `api/adapters/runpod.py` | GPU spot pricing |
| Lambda Labs | `api/adapters/lambda_labs.py` | GPU spot pricing |
| Hetzner Cloud | `api/adapters/hetzner.py` | EU-residency cloud pricing |

## LLM provider chain (`api/agent.py` rewrite)

Single multi-provider module with explicit fallback order. First provider
with a key set wins; on transient error, fall through to the next. All of
them use the OpenAI-compatible chat-completions shape where possible.

1. **Google Gemini** (`GEMINI_API_KEY`) — primary, 1k RPD, 250k TPM.
2. **Groq** (`GROQ_API_KEY`) — failover, 14.4k RPD, sub-second.
3. **Cerebras** (`CEREBRAS_API_KEY`) — third option, 1M tokens/day.
4. **Mistral La Plateforme** (`MISTRAL_API_KEY`) — EU residency.
5. **OpenRouter** (`OPENROUTER_API_KEY`) — backup.
6. **Cloudflare Workers AI** (`CLOUDFLARE_AI_TOKEN` + `CLOUDFLARE_ACCOUNT_ID`) — backup.
7. **Cohere** (`COHERE_API_KEY`) — last LLM resort.
8. **OpenAI** (`OPENAI_API_KEY`) — kept for compatibility with existing config.
9. **Templated explanation** — deterministic fallback when every provider is down.

The LLM still has zero scheduling authority; it only narrates.

## Wire-up changes

- `api/contracts.py` — extend `CandidateSlot` with new fields. Done up front
  so parallel agents never edit the same file.
- `regions.json` — add `GB` region (UK demo zone, lat/lng = London).
- `api/db/schema.sql` — add GB row to seed insert.
- `api/db/connection.py` — extend backfill list.
- `api/adapters/__init__.py` — register every new adapter in priority order.
- `scripts/prewarm_cache.py` — extend `_populated()` so the operator sees
  per-source coverage.
- `.env.example` — list every new key with the signup URL inline.
- `requirements.txt` — note: every new SDK is imported lazily inside the
  adapter, so missing packages just trigger silent-skip.

## Parallel build plan

Six sub-agents, each owning a disjoint set of adapter files, run in
parallel. They share no state — every adapter is a single file plus its own
cache namespace. After they return, the wire-up tasks (single-author) run
sequentially.

| Agent | Files |
|---|---|
| A — Grid data | `uk_carbon_intensity.py`, `elexon_bmrs.py`, `smard.py` |
| B — Cloud pricing (anonymous + GCP + Hetzner) | `aws_pricing_bulk.py`, `gcp_pricing.py`, `hetzner.py` |
| C — GPU pricing | `vast_ai.py`, `runpod.py`, `lambda_labs.py` |
| D — Weather backups | `visual_crossing.py`, `openweathermap.py`, `tomorrowio.py` |
| E — Misc context | `eia.py`, `climate_trace.py` |
| F — LLM rewrite | `api/agent.py` (full multi-provider) |

## Failure semantics (unchanged)

Every adapter fails silently. If a key is unset, an HTTP call 401s, or a
SDK isn't installed, the adapter logs at INFO/WARNING and leaves its fields
at the default value. The optimizer treats default values as
"signal unavailable" — it never refuses a job because of missing context.

## Out of scope for the 24-hour window

- ENTSO-E Transparency Platform (helpdesk gating, kept as an *override*
  if `ENTSOE_TOKEN` happens to be set).
- WattTime (EU is paid-only).
- Co2signal legacy endpoint (deprecated).
- Nord Pool / EPEX (no real free tier).
- OpenAI / Anthropic / Together (now require credit).
- Solcast / Meteomatics / Weatherbit (sales-form gated).
- ECMWF Open Data raw GRIB2 (parse cost too high for hackathon).
- CoreWeave (no public pricing API).
- Open Power System Data (effectively abandoned).
