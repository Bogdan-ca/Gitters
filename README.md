# GreenShift

**🟢 Live demo:** [huggingface.co/spaces/Bogdan-ca/greenshift](https://huggingface.co/spaces/Bogdan-ca/greenshift) — deployed on Hugging Face Spaces (Docker SDK, free CPU tier). Direct app URL: [bogdan-ca-greenshift.hf.space](https://bogdan-ca-greenshift.hf.space).

**Carbon-aware workload scheduler with an honest accounting layer.** A
deterministic optimizer picks every slot; an LLM only narrates what was
already decided. The dashboard runs the optimizer head-to-head against a
carbon-blind baseline load balancer in real time — same jobs, same hydrated
candidate pool, only the policy differs — so the savings claim is auditable.

## One-pager — technical report

**Problem.** Cloud workloads run wherever the load balancer pinned them —
usually the data's home region. Two jobs of identical compute can emit
10× different carbon depending on the grid mix and the hour they run.
Existing carbon-aware schedulers either (a) pick the cleanest region
naively (ignoring transfer/coldstart cost), (b) use grid *averages*
instead of marginal intensity (the wrong number for a new kWh of load),
or (c) wave LLMs at the problem and let probabilistic output drive
scheduling decisions.

**Approach.** GreenShift separates *deciding* from *narrating*. A pure,
deterministic optimizer (`api/optimizer.py`, no I/O, no clock reads,
115 unit tests pin the math) scores every (region, hour) candidate slot
on the next 48 h horizon and picks the minimum. An LLM agent
(`api/agent.py`, 8-provider chain + templated fallback) receives the
chosen slot post-hoc and produces a string for the audit trail — it
cannot mutate decisions, ever. The two halves meet only through the
immutable `Decision` audit row.

**Architecture (4 layers).**

```
┌─────────────────────────────────────────────────────────────────────┐
│ Streamlit dashboard — 4 tabs (Simulation · Grid · Sustainability ·   │
│ Audit). Live energy map, side-by-side cumulative-carbon timelines,   │
│ per-job AI insight, decision waterfall.                              │
└──────────────────────────────┬──────────────────────────────────────┘
                               │ HTTP (polled w/ disk + DB cache)
┌──────────────────────────────▼──────────────────────────────────────┐
│ FastAPI gateway — 15 endpoints. /jobs (full pipeline), /live (20-zone │
│ map snapshot), /sustainability (~40 signals/region), /simulation/*   │
│ (baseline-vs-GreenShift twin runs), /agent/plan (LLM sandbox),       │
│ /decisions, /budgets, /load.                                         │
└──────────────────────────────┬──────────────────────────────────────┘
                               │
        ┌──────────────────────┼──────────────────────┐
        ▼                      ▼                      ▼
┌──────────────┐    ┌────────────────────┐    ┌──────────────────┐
│  Optimizer   │    │  Adapter pipeline   │    │  LLM agent chain │
│  (pure func) │    │  43 sources, prio-  │    │  Gemini → Groq → │
│  marginal CI │    │  ordered, silent-   │    │  Cerebras → … →  │
│  + transfer  │    │  skip on failure    │    │  templated FB    │
│  + renew     │    │  (Electricity Maps, │    │  (post-hoc only, │
│  discount +  │    │  ENTSO-E, NESO,     │    │  cannot mutate   │
│  neg-price   │    │  Energinet, EIA,    │    │  decisions)      │
│  short-circ. │    │  WRI, Ember, Boa-   │    └──────────────────┘
└──────────────┘    │  vizta, Open-Meteo, │
                    │  AWS, Hetzner …)    │
                    └─────────┬───────────┘
                              ▼
                    ┌─────────────────────┐
                    │ greenshift.db       │
                    │ TTL kv cache,       │
                    │ decisions, budgets, │
                    │ /sustainability     │
                    │ snapshot (1h TTL)   │
                    └─────────────────────┘
```

**Honest accounting (the load-bearing differentiator).** GreenShift
refuses four common ways carbon-aware schedulers lie to themselves:

1. **Marginal over average.** When `fossil_pct > 20`, the new kWh is
   priced at the IEA gas-on-margin proxy (490 g/kWh), not the grid
   average. New load runs on the marginal generator.
2. **Renewable share is a 30 % discount, not 100 %.** Wind+solar
   dominating the local mix is not a certified clean kWh; the
   interconnector may still have fossil on margin.
3. **Cross-region jobs pay transfer + coldstart.** Moving 50 GB of
   data and warming a target region's image pull costs real grams.
   Both are scored.
4. **Pipeline overhead is reported, not hidden.** Every `Decision`
   carries an `overhead` ledger (LLM Wh + adapter HTTP + scoring +
   DB writes). The simulator's net-savings number subtracts it. If
   the LLM ever costs more than its scheduling delivers, you see it.

**Resilience.** Every adapter silent-skips on missing creds or upstream
failure; the optimizer never sees which sources contributed which
fields. The LLM chain walks 8 providers and falls through to a
deterministic template if all fail. The dashboard caches every
endpoint to disk + DB so a cold restart paints from the last known-good
snapshot rather than going blank. The decision pipeline is built so a
job is *never* refused for upstream flakiness.

**Measured behaviour.** With the simulator firing twin jobs (one
baseline-pinned, one GreenShift-routed) the dashboard plots cumulative
carbon side-by-side. Typical observed savings on a mixed EU+NA fleet
hover at 30–55 % (varies by hour-of-day and zone availability), net of
pipeline overhead. The benchmark runner (`scripts/run_benchmark.py`)
writes a CSV that the audit-tab waterfall renders into a four-bar
breakdown: naive total → region-shift savings → curtailment-bonus
savings → GreenShift total.

**Limitations.** Free-tier Hugging Face egress is slow enough that
`/sustainability` cold-cache calls can run 60 s+ on first hit (DB cache
mitigates this on restart). Some adapters (EM free tier, several
EIA/ENTSO-E datasets) require API keys; without them the regions in
question fall back to country-level annual averages. The agent is
exercised on a per-decision basis but doesn't yet feed back into the
optimizer (no closed-loop learning by design — that's the LLM-can't-
mutate-decisions principle).

**Repo navigation.** Code under `api/`, dashboard under `dashboard/`,
docs under `docs/`. Detailed mechanics in
[`docs/optimizer.md`](docs/optimizer.md),
[`docs/architecture.md`](docs/architecture.md),
[`docs/adapters.md`](docs/adapters.md),
[`docs/agent.md`](docs/agent.md). Tests run with
`pytest` (128 currently, all green).

## What's in the box

- **FastAPI backend** (`api/`) — 15 HTTP endpoints. `POST /jobs` runs the
  full optimizer pipeline; `GET /live` returns a current-hour energy-map
  snapshot for 20 regions; `GET /sustainability` aggregates ~40 sustainability
  signals (water, air, e-waste, embodied carbon, regulatory badges);
  `/simulation/*` drives the side-by-side baseline-vs-GreenShift demo;
  `POST /agent/plan` lets an LLM propose schedules in a read-only sandbox
  for an apples-to-apples comparison against the optimizer.
- **Streamlit dashboard** (`dashboard/app.py`) — four tabs: live simulation
  with twin cumulative-carbon timelines, live grid-status energy map,
  live regional sustainability cards, team carbon budgets. Every cell on
  every card carries a live reading for that zone.
- **Adapter pipeline** (`api/adapters/`) — 43 adapters wired in priority
  order. Every one silent-skips on missing creds or upstream failure;
  the optimizer never sees which sources contributed which fields.
- **Pure deterministic optimizer** (`api/optimizer.py`) — no I/O, no clock
  reads, no LLM calls. 115 unit tests pin the math.
- **20 regions** — 15 EU bidding zones (DE, DK1, ES, RO, FR, GB, NL, BE, AT,
  PT, IT-NORD, PL, SE3, FI, NO2) plus 5 US balancing authorities (CAISO,
  ERCOT, NYISO, PJM, BPA).

## The headline demo

A single `docker compose up` brings up backend + dashboard. The simulator
auto-starts and begins firing synthetic jobs through *both* schedulers
twice per cycle:

- **Baseline lane** (`mode="baseline"`) — pins compute to the data's home
  region, the dominant real-world LB pattern.
- **GreenShift lane** (`mode="honest"`) — marginal-intensity correction +
  cross-region transfer surcharge + renewable-share discount + negative-price
  short-circuit.

The dashboard's first tab plots two cumulative-carbon lines diverging in
real time, with a "net savings after pipeline overhead" headline. The
simulator does not hide its own cost: every decision carries an
`overhead` ledger (LLM + adapter HTTP + scoring + DB writes), and the
delivered-savings claim subtracts it.

## Quickstart — Docker

```bash
cp .env.example .env   # every key is OPTIONAL — leave blank for the no-auth demo
docker compose up
```

- **API**: http://localhost:8000  (FastAPI, Swagger at `/docs`)
- **Dashboard**: http://localhost:8501

Optional one-shot profiles:

```bash
docker compose --profile prewarm up prewarm        # warm the SQLite cache for next 48h
docker compose --profile benchmark up benchmark    # write benchmarks/results.csv (waterfall slide)
docker compose --profile simulator up simulator    # external HTTP load-balancer demo
```

## Quickstart — bare metal

Three terminals.

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
python scripts/init_db.py

# 1. backend
uvicorn api.main:app --reload --port 8000

# 2. dashboard
streamlit run dashboard/app.py --server.port 8501

# 3. (optional) prewarm cache before a demo
python scripts/prewarm_cache.py
```

The zero-keys configuration still hydrates real carbon intensity for GB
(NESO), DK1 (Energinet), FR (RTE éCO2mix), US-CAL (CAISO public CSV), and
NO2 (Statnett hydro-floor); real day-ahead prices for DE / DK1 / ES / FR /
RO via Energy-Charts and GB via Elexon BMRS; weather everywhere via
Open-Meteo; AWS + Azure cloud pricing via the anonymous bulk endpoints.
Other EU zones fall back to a 350 g/kWh constant. The LLM agent falls
through to the templated explanation. The decision pipeline never refuses
a job because of upstream flakiness.

## Optimizer modes

`JobManifest.mode` selects between four scoring policies on the same
hydrated candidate pool. The full mechanics, constants, and worked
examples live in [`docs/optimizer.md`](docs/optimizer.md).

| Mode               | What it does                                                                  |
|--------------------|-------------------------------------------------------------------------------|
| `naive`            | Strawman baseline: grid-average × kWh, no marginal correction, no transfer.   |
| `honest`           | Default. Marginal estimator + transfer/coldstart + renewable-share discount.  |
| `curtailment_only` | Hard filter to renewable-rich slots; falls back to global min if none pass.   |
| `negative_price`   | Hard filter to slots where the day-ahead market clears below zero.            |
| `baseline`         | Carbon-blind LB strawman (used by the simulator). Picks via `scheduler_strategy`. |

## Sustainability snapshot

`GET /sustainability` projects per-region water stress, drought status,
air quality (PM2.5 + AQI), community-burden percentile, e-waste recycling
rate, embodied-carbon reference per server, country-level renewable share,
plus operator (RE100 / SBTi) and regulatory (EU 2024/1364, EnEfG, EU CoC,
CNDCP) badges. The dashboard's third tab renders one card per region with
the field-level provenance attached. Sources include WRI Aqueduct,
USGS NWIS, JRC EDO, US Drought Monitor, OpenAQ, EPA EJScreen, Eurostat,
UN Global E-Waste Monitor, Boavizta, World Bank, Ember Climate, EPA eGRID,
and GHG Protocol — every one silent-skipping when unreachable.

Full source catalog: [`docs/sustainability-sources.md`](docs/sustainability-sources.md).

## Honest cost accounting

GreenShift is opinionated about not lying to itself:

- **Marginal intensity over grid average.** When `fossil_pct > 20`, swap
  the grid average for the IEA gas-on-margin proxy (490 g/kWh). The new
  kWh GreenShift schedules costs the *marginal* rate, not the *average*.
- **Renewable discount is 30%, not zero.** Wind+solar dominating the local
  mix is not the same as a certified clean kWh. The interconnector may
  still have fossil on margin.
- **Negative-price short-circuit.** When wholesale clears below zero,
  execution carbon is set to zero — no rational consumer is bidding
  against the load — but transfer/coldstart for cross-region runs still
  cost.
- **Pipeline overhead is reported.** Every `Decision` carries an
  `overhead` ledger (LLM + adapters + scoring + DB). The simulator's
  net-savings number subtracts it.
- **The LLM has zero scheduling authority.** It receives the chosen slot
  and the trace, and produces a string. It cannot mutate the decision.
  If every provider in the chain fails, a deterministic templated
  explanation is returned.

## LLM provider chain

`api/agent.py` walks providers in this order; first key set wins, on
malformed JSON it falls through to the next. Recommended hackathon stack:
Gemini primary, Groq secondary.

```
Gemini → Groq → Cerebras → Mistral → OpenRouter → Cloudflare AI
       → Cohere → OpenAI → templated fallback
```

Per-provider env vars and free-tier limits: [`HOW_TO_USE.md`](HOW_TO_USE.md#llm-provider-chain--apiagentpy).

## Repo layout

```
api/
  main.py              FastAPI app — 15 HTTP endpoints
  contracts.py         Frozen Pydantic models (JobManifest, Decision, …)
  orchestrator.py      Job lifecycle: build candidates → hydrate → score → log
  optimizer.py         Pure deterministic scoring core (4 modes)
  agent.py             LLM provider chain (8 providers + templated fallback)
  agent_planner.py     LLM-as-planner sandbox (tool-using agent)
  sandbox.py           Read-only world for /agent/plan
  simulator.py         In-process baseline-vs-GreenShift traffic generator
  insights.py          Aggregates simulator pairs, narrates with LLM
  live.py              60s in-memory cache for /live
  sustainability.py    Aggregates the sustainability adapter slice
  load.py              In-memory fleet utilization tracker
  budget.py            Per-team carbon quota (with refusal path)
  decisions.py         Immutable decision log
  zones.py             Region grouping + cluster metadata
  baseline.py          Carbon-blind LB strategies (source_pin, round_robin, …)
  overhead.py          Pipeline-overhead ledger
  adapters/            43 data-source adapters + base.py protocol
  db/
    schema.sql         5 tables: cache, budgets, budget_ledger, decisions, regions
    connection.py      aiosqlite helper

dashboard/
  app.py               Streamlit UI — 4 tabs (Simulation, Grid, Sustainability, Budget)
  cache.py             On-disk fallback cache for the dashboard

scripts/
  init_db.py           Apply schema, seed regions + demo budgets
  prewarm_cache.py     Walk every adapter against next 48h × all regions
  run_benchmark.py     Naive vs honest waterfall CSV
  run_agent_benchmark.py  /agent/plan harness — agent vs optimizer
  load_balancer.py     ANSI-rendered external HTTP load-balancer demo
  scenarios.py         Curated demo job submissions
  seed_decisions.py    Backfill decisions table for empty-DB demos

tests/                 pytest, no external network — 115 tests across 10 files
benchmarks/            CSV outputs read by the dashboard waterfall + agent panel
docs/                  Internal engineering docs (architecture, adapters, agent, …)
HOW_TO_USE.md          Per-API user-facing how-to (signup links, smoke curls)
docker-compose.yml     init → api → dashboard, with prewarm/benchmark/simulator profiles
```

## Documentation map

User-facing:
- [`HOW_TO_USE.md`](HOW_TO_USE.md) — per-API guide with signup links and smoke curls.

Engineering docs (`docs/`):
- [`architecture.md`](docs/architecture.md) — system diagram, adapter protocol, hydration order, failure semantics.
- [`api.md`](docs/api.md) — every HTTP endpoint with request/response shapes and curl/httpx examples.
- [`contracts.md`](docs/contracts.md) — field-by-field model definitions.
- [`optimizer.md`](docs/optimizer.md) — the four modes, marginal estimator, worked example, test coverage.
- [`agent.md`](docs/agent.md) — LLM provider chain mechanics + prompt template.
- [`adapters.md`](docs/adapters.md) — adapter-by-adapter reference.
- [`live.md`](docs/live.md) — `/live` and `/live/{region}` internals + cache layers.
- [`sustainability-sources.md`](docs/sustainability-sources.md) — full sustainability source catalog.
- [`internals.md`](docs/internals.md) — DB schema, budget ledger, load tracker.
- [`setup.md`](docs/setup.md) — env vars, region table, troubleshooting.
- [`operations.md`](docs/operations.md) — demo runbook, cache hygiene.
- [`development.md`](docs/development.md) — adding a new adapter or region.
- [`testing.md`](docs/testing.md) — what's tested, how to run.
- [`architecture-plan.md`](docs/architecture-plan.md) — original parallel-build plan.

## Tests

```bash
pytest tests/ -v
```

No external network, no keys needed. The optimizer is the testable core
(7 tests pin the modes and worked example); the rest cover adapter
parsers, endpoints, the LLM fallback chain, the simulator, and the
live/sustainability snapshot caches.

## License & attribution

Built for GitGoodHack. Adapter sources are credited per CC-BY / OGL /
Etalab / Copernicus / IEA terms in `SustainabilitySnapshot.attributions`
on every `/sustainability` response, and per-source notes in
[`docs/sustainability-sources.md`](docs/sustainability-sources.md).
