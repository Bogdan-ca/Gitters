# Setup

The "I just cloned this repo, how do I get it running" doc. For the
end-user how-to (which API does what) see
[`../HOW_TO_USE.md`](../HOW_TO_USE.md). For architecture see
[`./architecture.md`](./architecture.md). For demo runbook see
[`./operations.md`](./operations.md).

> **Don't want to run anything locally?** A live deployment is online at
> [huggingface.co/spaces/Bogdan-ca/greenshift](https://huggingface.co/spaces/Bogdan-ca/greenshift)
> (Hugging Face Spaces, Docker SDK, free CPU tier). It runs the same
> single-container build defined in [`../deploy/huggingface/`](../deploy/huggingface/).

## Python version

Python 3.10 or newer. The codebase uses `from __future__ import
annotations` plus PEP 604 `X | Y` unions throughout, dataclass fields
with `field(default_factory=...)`, and `typing.Protocol` from the
modern positional-form. Python 3.9 will fail at import time on
`api/contracts.py`.

`requirements.txt` does not pin Python via a marker. CI / local dev
target 3.10+; 3.11 and 3.12 also work.

## Virtualenv + dependencies

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

What you are installing:

| Group         | Packages                                                                            |
|---------------|-------------------------------------------------------------------------------------|
| Web           | `fastapi`, `uvicorn[standard]`, `pydantic>=2.6`, `httpx`                            |
| DB            | `aiosqlite`, `python-dotenv`                                                        |
| LLM clients   | `openai`, `google-generativeai`, `mistralai`, `cohere`                              |
| External data | `entsoe-py`, `pandas`                                                               |
| Dashboard     | `streamlit`, `pydeck`, `plotly`                                                     |
| Tests         | `pytest`, `pytest-asyncio`                                                          |

Note on the LLM clients: `openai` is also reused as the
OpenAI-compatible client for Groq, Cerebras, and OpenRouter. The
adapter for each provider imports its SDK lazily inside
`agent.py`, so a provider whose SDK fails to import just becomes
another silent-skip in the chain.

## Database init

```bash
python scripts/init_db.py
```

What it does:

1. Loads `api/db/schema.sql` and applies it via `executescript`.
   Schema is idempotent (`CREATE TABLE IF NOT EXISTS`,
   `INSERT OR IGNORE`).
2. Runs `_migrate_regions_cloud_columns` first to add
   `aws_region` / `azure_region` columns to a pre-existing `regions`
   table from before those columns existed (no-op on a fresh DB).
3. Backfills cloud-region columns for the six pre-existing rows
   (`DE`, `DK1`, `ES`, `RO`, `FR`, `GB`) when they are NULL.
4. Seeds the demo team budgets:
   - `acme-research`: 5,000,000 g for the current month.
   - `acme-platform`: 10,000,000 g for the current month.
   `INSERT OR IGNORE` so re-running is safe.

Default DB path is `greenshift.db` in the current working directory.
Override via `GREENSHIFT_DB=/path/to/file.db` in `.env` or the
environment.

The schema has 5 tables: `cache`, `budgets`, `budget_ledger`,
`decisions`, `regions`. See [`./internals.md`](./internals.md) for the
table-by-table walkthrough.

## .env configuration

Copy the template:

```bash
cp .env.example .env
```

Every key in `.env.example` is **optional**. Adapters and LLM
providers silent-skip when their key is unset. The zero-key
configuration is a valid demo target — see the "Quick start (zero
keys, no signup)" section of [`../HOW_TO_USE.md`](../HOW_TO_USE.md).

### Grid data

| Env var                  | Provider                | Required for                                                            |
|--------------------------|-------------------------|-------------------------------------------------------------------------|
| `ELECTRICITYMAPS_TOKEN`  | ElectricityMaps         | Real carbon intensity for one (paid) EU zone. Free tier locks to one zone — pick at signup. |
| `ENTSOE_TOKEN`           | ENTSO-E Transparency    | Optional override for prices + generation mix in EU zones. Helpdesk-gated, 1-3 working days. |
| `EIA_API_KEY`            | US DoE Energy Info Admin | Hourly fuel-mix-derived intensity for the 5 US BAs (CAISO / ERCOT / NYISO / PJM / BPA). |

Without any of these, you still get carbon intensity for GB (NESO,
no auth), DK1 (Energinet), FR (RTE eCO2mix), US-CAL (CAISO public
CSV), and NO2 (Statnett hydro-floor); the rest of the EU falls back
to a 350 g/kWh constant.

### Weather

| Env var                  | Provider          | Notes                                              |
|--------------------------|-------------------|----------------------------------------------------|
| `VISUALCROSSING_API_KEY` | Visual Crossing   | 1k records/day. Has solar radiation.               |
| `OPENWEATHERMAP_API_KEY` | OpenWeatherMap    | 1M calls/month. Wind only on free tier.            |
| `TOMORROWIO_API_KEY`     | Tomorrow.io       | 500/day. Solar paywalled.                          |

Open-Meteo is the no-auth primary and covers every
`regions.json` coordinate. The above only fill fields the primary
missed. NASA POWER (no auth) is the climatological tail-fallback and
needs no env var.

### Cloud / GPU pricing

| Env var               | Provider     | Field populated                                            |
|-----------------------|--------------|------------------------------------------------------------|
| `VAST_AI_API_KEY`     | Vast.ai      | `gpu_spot_price_usd_per_hour`, `gpu_provider="vast_ai"`    |
| `RUNPOD_API_KEY`      | RunPod       | GPU fields if cheaper than Vast                            |
| `LAMBDA_LABS_API_KEY` | Lambda Labs  | GPU fields if cheaper than Vast / RunPod                   |
| `HETZNER_API_TOKEN`   | Hetzner      | `hetzner_price_eur_per_hour` (EU residency)                |
| `GCP_API_KEY`         | GCP Billing  | `gcp_price_usd_per_hour`                                   |

AWS pricing has two paths: `AWSSpotAdapter` (boto3, requires AWS
creds) and `AWSPricingBulkAdapter` (anonymous CDN, fills only when
boto3 didn't). The bulk path needs no env vars. Azure Retail Prices
is also no-auth.

### LLM provider chain

The agent walks providers in this fixed order; first key set wins.
Recommended hackathon stack: `GEMINI_API_KEY` as primary,
`GROQ_API_KEY` as secondary.

| #   | Env vars                                                     | Free tier                  |
|-----|--------------------------------------------------------------|----------------------------|
| 1   | `GEMINI_API_KEY`, `GEMINI_MODEL`                             | 15 RPM, 1k RPD, 250k TPM   |
| 2   | `GROQ_API_KEY`, `GROQ_MODEL`                                 | 30 RPM, 14.4k RPD          |
| 3   | `CEREBRAS_API_KEY`, `CEREBRAS_MODEL`                         | 1M tokens/day              |
| 4   | `MISTRAL_API_KEY`, `MISTRAL_MODEL`                           | ~1 RPS, 1B tokens/month    |
| 5   | `OPENROUTER_API_KEY`, `OPENROUTER_MODEL`                     | 50 RPD without credits     |
| 6   | `CLOUDFLARE_AI_TOKEN`, `CLOUDFLARE_ACCOUNT_ID`, `CLOUDFLARE_AI_MODEL` | 10k Neurons/day    |
| 7   | `COHERE_API_KEY`, `COHERE_MODEL`                             | 1k calls/month             |
| 8   | `OPENAI_API_KEY`, `OPENAI_MODEL`                             | $5 minimum credit          |

If every provider fails or every key is unset, the agent returns the
deterministic templated explanation. The decision is unaffected — the
LLM has zero scheduling authority.

### Storage

| Env var          | Default          | Notes                                          |
|------------------|------------------|------------------------------------------------|
| `GREENSHIFT_DB`  | `greenshift.db`  | Path to the single SQLite file. CWD-relative.  |

`python-dotenv` loads `.env` at package import (`api/__init__.py`),
so the FastAPI app, the prewarm script, and the test suite all see
the same env. Restart processes after editing `.env`.

## Running the three processes

Three terminals (or three tmux panes / three Codespaces tasks).

### Terminal 1 — backend

```bash
uvicorn api.main:app --reload --port 8000
```

Lifespan handler (`api/main.py::lifespan`) runs `init_db()` on
startup, then `load.configure(...)` to register every region from the
`regions` table with the in-memory fleet simulator. `--reload` watches
the `api/` tree.

### Terminal 2 — dashboard

```bash
streamlit run dashboard/app.py --server.port 8501
```

Polls `http://localhost:8000/live`, `/load`, `/decisions`. The Trace
tab reads from the `decisions` SQLite table via the gateway.

### Terminal 3 — prewarm (one-shot)

```bash
python scripts/prewarm_cache.py
```

Not a long-running process. Builds a 20-region x 48-hour grid, walks
every adapter, prints per-adapter coverage, exits. Run it once after
init, and again ~30 min before the demo.

## Smoke tests

Health check:

```bash
curl http://localhost:8000/healthz
# {"status":"ok"}
```

Live energy map (every region in one payload, sub-100ms after warm-up):

```bash
curl http://localhost:8000/live | jq
```

Single region:

```bash
curl http://localhost:8000/live/GB | jq
```

Submit a job (uses scenario 4, the negative-price demo, paste-able
without the scenarios.py wrapper):

```bash
curl -X POST http://localhost:8000/jobs \
  -H "Content-Type: application/json" \
  -d "$(cat <<'EOF'
{
  "job_id": "smoke-1",
  "deadline": "2099-01-01T00:00:00Z",
  "compute": {"cpu": 4, "memory_gb": 16},
  "estimated_kwh": 5.0,
  "data_size_gb": 10.0,
  "source_region": "DE",
  "allowed_regions": ["DE", "FR", "ES"],
  "team": "acme-research",
  "mode": "honest"
}
EOF
)"
```

Budget status:

```bash
curl http://localhost:8000/budgets/acme-research | jq
```

Recent decisions:

```bash
curl 'http://localhost:8000/decisions?team=acme-research&limit=10' | jq
```

Fleet load snapshot:

```bash
curl http://localhost:8000/load | jq
```

## Running tests

```bash
pytest tests/ -v
```

The test suite hits **no external network**. No keys are needed.
Adapters are not called from the optimizer tests; the optimizer is
the pure deterministic core and that's what's tested. The tests use
hand-built `CandidateSlot` objects to exercise mode filters,
marginal-intensity branches, transfer / cold-start arithmetic, and
the load-spreading bias.

## Region table

20 regions. The first 15 are EU; the last 5 are US balancing
authorities. Lat/lng are capital-city coordinates per the integration
spec. ENTSO-E EICs are populated for EU only; US rows leave it
empty (ENTSO-E is European-only). EIA respondent codes are populated
for US only.

| Code     | Display name                  | Lat     | Lng      | AWS region     | Azure region          | EMaps zone     | ENTSO-E EIC          | EIA  |
|----------|-------------------------------|---------|----------|----------------|-----------------------|----------------|----------------------|------|
| `DE`     | Germany                       | 52.52   | 13.40    | eu-central-1   | germanywestcentral    | DE             | 10Y1001A1001A83F     | —    |
| `DK1`    | Denmark West                  | 56.16   | 10.20    | eu-north-1     | swedencentral         | DK-DK1         | 10YDK-1--------W     | —    |
| `ES`     | Spain                         | 40.42   | -3.70    | eu-south-2     | spaincentral          | ES             | 10YES-REE------0     | —    |
| `RO`     | Romania                       | 44.43   | 26.10    | eu-central-1   | germanywestcentral    | RO             | 10YRO-TEL------P     | —    |
| `FR`     | France                        | 48.85   | 2.35     | eu-west-3      | francecentral         | FR             | 10YFR-RTE------C     | —    |
| `GB`     | Great Britain                 | 51.51   | -0.13    | eu-west-2      | uksouth               | GB             | 10YGB----------A     | —    |
| `NL`     | Netherlands                   | 52.37   | 4.90     | eu-west-1      | westeurope            | NL             | 10YNL----------L     | —    |
| `BE`     | Belgium                       | 50.85   | 4.35     | eu-west-1      | westeurope            | BE             | 10YBE----------2     | —    |
| `AT`     | Austria                       | 48.21   | 16.37    | eu-central-1   | germanywestcentral    | AT             | 10YAT-APG------L     | —    |
| `PT`     | Portugal                      | 38.72   | -9.14    | eu-south-2     | spaincentral          | PT             | 10YPT-REN------W     | —    |
| `IT-NORD`| Italy North                   | 45.46   | 9.19     | eu-south-1     | italynorth            | IT-NO          | 10Y1001A1001A73I     | —    |
| `PL`     | Poland                        | 52.23   | 21.01    | eu-central-1   | polandcentral         | PL             | 10YPL-AREA-----S     | —    |
| `SE3`    | Sweden Central (SE3)          | 59.33   | 18.07    | eu-north-1     | swedencentral         | SE-SE3         | 10Y1001A1001A46L     | —    |
| `FI`     | Finland                       | 60.17   | 24.94    | eu-north-1     | swedencentral         | FI             | 10YFI-1--------U     | —    |
| `NO2`    | Norway South (NO2)            | 58.97   | 5.73     | eu-north-1     | norwayeast            | NO-NO2         | 10YNO-2--------T     | —    |
| `US-CAL` | US California (CAISO)         | 36.78   | -119.42  | us-west-1      | westus                | US-CAL-CISO    | —                    | CISO |
| `US-TEX` | US Texas (ERCOT)              | 31.97   | -99.90   | us-east-2      | southcentralus        | US-TEX-ERCO    | —                    | ERCO |
| `US-NY`  | US New York (NYISO)           | 40.71   | -74.00   | us-east-1      | eastus                | US-NY-NYIS     | —                    | NYIS |
| `US-MIDA`| US Mid-Atlantic (PJM)         | 39.95   | -75.16   | us-east-1      | eastus                | US-MIDA-PJM    | —                    | PJM  |
| `US-NW`  | US Pacific Northwest (BPA)    | 45.52   | -122.68  | us-west-2      | westus2               | US-NW-BPAT     | —                    | BPAT |

### Adapter pinning by region

A few adapters mutate only one region. Useful when reading logs:

| Adapter             | Mutates only          |
|---------------------|-----------------------|
| UK Carbon Intensity | `GB`                  |
| Energinet           | `DK1`                 |
| Elexon BMRS         | `GB`                  |
| SMARD               | `DE`                  |
| REE Spain           | `ES`                  |
| RTE eCO2mix         | `FR`                  |
| EIA                 | 5 US BAs (CAISO/ERCOT/NYISO/PJM/BPA) |
| CAISO               | `US-CAL`              |
| Statnett            | `NO2`                 |

The other adapters (ElectricityMaps, EnergyCharts, ENTSOE \*, Climate
TRACE, AWS Spot, AWS Bulk, Azure Retail, GCP, Hetzner, Vast, RunPod,
Lambda Labs, Open-Meteo, Visual Crossing, OpenWeatherMap,
Tomorrow.io, NASA POWER) iterate every region in the slot list.

## Troubleshooting

### `database is locked` errors

SQLite allows only one writer at a time. Symptoms: an
`OperationalError: database is locked` traceback in the gateway log
when the prewarm script is running concurrently. Resolution:

- During a demo, run prewarm BEFORE starting the gateway, or wait for
  prewarm to finish before submitting jobs.
- `aiosqlite` retries briefly but does not retry indefinitely. If a
  process is stuck, `pkill -f uvicorn` and `pkill -f streamlit` and
  re-start.
- Long-running concurrent writes between the prewarm script and the
  gateway in production would need WAL mode + a write-coalescer.
  GreenShift's hackathon scope assumes one writer at a time.

### `ELECTRICITYMAPS_TOKEN` only fills one zone

Free tier of ElectricityMaps locks to one zone, picked at signup. The
other EU zones fall back to a 350 g/kWh constant via the adapter's
fallback branch. This is by design — for the other zones the gov
sources (NESO for GB, Energinet for DK1, RTE for FR, Statnett for
NO2) override the constant when they run later in the pipeline.

If your demo zone is none of those, set up `EIA_API_KEY` for US zones
or accept the constant for hours where no gov source has data. The
free-tier zone-lock is documented at
https://api-portal.electricitymaps.com/.

### REE Spain returns 400s

Red Electrica de Espana's API is famously flaky. The adapter cascades
`time_trunc=hour` -> `time_trunc=day` -> silent-skip. You will see
warning lines like `adapter ree_spain failed: ...` when both
fallbacks fail. ENTSO-E generation wins on conflict, so as long as
either ENTSO-E covered ES or the warning is from a zone that doesn't
matter for your demo, the warnings are expected and not a bug.

### Climate TRACE v6 returns 404

The `/v6/country/emissions/{ISO3}` endpoint shape currently 404s.
The adapter parses defensively and silent-skips. The
`regional_emissions_inventory_mt` field stays None; the agent's
narrative just doesn't mention the inventory.

When Climate TRACE publishes a stable v7 endpoint, update the
adapter's URL — but until then the warning in the prewarm log is
expected. Don't try to "fix" it.

### Tests fail with `ModuleNotFoundError: api`

Run pytest from repo root, not from inside `tests/`. The repo doesn't
install itself as a package; `sys.path` resolution relies on cwd.

### Streamlit dashboard shows "connection refused"

The dashboard hits `http://localhost:8000/live`. Make sure the
gateway is running on port 8000 (or update the dashboard's API base
URL). The dashboard does not start the gateway; they are independent
processes.

### Long start-up time on first `GET /live`

Cold cache. The first request walks 27 adapters across 20 regions
synchronously through the SQLite cache layer, which on a fresh
database is all-misses. Run `python scripts/prewarm_cache.py` first
to warm the cache; subsequent `/live` calls land sub-100ms because
the in-memory 60-second cache plus the SQLite TTL cache absorb the
cost.

## See also

- [`./architecture.md`](./architecture.md) — how the pieces fit
- [`./operations.md`](./operations.md) — demo runbook
- [`../HOW_TO_USE.md`](../HOW_TO_USE.md) — every API by name
- [`../README.md`](../README.md) — minimum-to-run summary
- [`../architecture-plan.md`](../architecture-plan.md) — original parallel-build plan
