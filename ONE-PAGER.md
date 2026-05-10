# GreenShift — 1-Page Technical Summary

**Microsoft × University of Bucharest Hackathon 2026 · Sustainability / Green Ops**

## Hypothesis

> A real-world load balancer pins compute to the data's home region. We can
> route the same job to a cleaner-grid region for **30–80 % less CO₂ per
> request**, paying back the cross-region transfer + pipeline overhead in
> the same decision — and prove it head-to-head against the naive baseline,
> live.

## What it is

A carbon-aware workload scheduler with an **honest accounting layer**. A
deterministic optimizer picks every slot; an LLM only narrates what was
already decided. The dashboard runs the optimizer **side-by-side** against a
carbon-blind baseline load balancer in real time — same jobs, same hydrated
candidate pool, only the policy differs — so every gCO₂ saved is auditable.

## Architecture (one diagram)

```
┌─ FastAPI backend ──────────────────────────────────────────────────────┐
│  POST /jobs ── orchestrator ── 43 adapters (silent-skip) ── optimizer  │
│                                                          (4 modes)     │
│                                                                        │
│  GET /live · /sustainability · /load · /simulation/* · /agent/plan     │
└────────────────────────────────────────────────────────────────────────┘
                                ▲
                    Streamlit dashboard · 4 tabs
                  (Simulation · Grid · Sustainability · Audit)
```

**20 regions.** 15 EU bidding zones (DE, DK1, ES, FR, GB, NL, BE, AT, PT,
IT-NORD, PL, RO, SE3, FI, NO2) + 5 US BAs (CAISO, ERCOT, NYISO, PJM, BPA).

## Where the data comes from

Every adapter silent-skips on missing creds; the optimizer never sees which
sources contributed which fields. Zero-key demo still hydrates real data
for the regions below.

| Layer                      | Source (live, no key)                                                                  | License        |
| -------------------------- | -------------------------------------------------------------------------------------- | -------------- |
| Grid carbon intensity      | NESO (GB), Energinet (DK1), RTE éCO₂mix (FR), CAISO OASIS (US-CAL), Statnett (NO2)     | CC-BY-4.0      |
| EU fuel mix + day-ahead    | Energy-Charts (DE/DK1/ES/FR/RO), Elia (BE), REE (ES), SMARD (DE)                       | CC-BY-4.0      |
| Day-ahead prices (GB)      | Elexon BMRS                                                                            | open           |
| Annual grid EF (US)        | EPA eGRID                                                                              | public domain  |
| Country mix fallback       | Ember Climate                                                                          | CC-BY-4.0      |
| Asset-level emissions      | Climate TRACE                                                                          | CC-BY-4.0      |
| Weather                    | Open-Meteo                                                                             | CC-BY-4.0      |
| Water stress / drought     | WRI Aqueduct v4, USGS NWIS, JRC EDO, US Drought Monitor                                | CC-BY-4.0 / PD |
| Air quality                | OpenAQ v3                                                                              | CC-BY-4.0      |
| Community burden (US)      | EPA EJScreen                                                                           | public domain  |
| Embodied carbon            | Boavizta API                                                                           | open           |
| E-waste                    | UN Global E-Waste Monitor, Eurostat `env_waselee`                                      | CC-BY          |
| Cloud pricing              | AWS bulk pricing JSON, Azure retail prices, GCP region-carbon                          | open / Apache  |
| Optional keyed feeds       | ENTSO-E, Tomorrow.io, OpenWeatherMap, Visual Crossing, EIA, Vast.ai, Lambda, RunPod    | varies         |

Full catalog with URLs, cadence, and adapter wiring:
[`docs/sustainability-sources.md`](docs/sustainability-sources.md).

## Measured impact

From `benchmarks/results.csv` (60 jobs, naive vs honest, deterministic):

- **Avg naive estimate:** ~10.6 kg CO₂ per job
- **Avg honest savings:** ~8.8 kg CO₂ per job (≈ **83 % reduction**)
- **Pipeline overhead is in the ledger** (LLM + adapters + scoring + DB
  writes) and is *subtracted* before the savings number is reported.

The simulator runs continuously in the dashboard, plotting two cumulative
gCO₂ lines (baseline vs GreenShift) — the savings are not a static
benchmark, they tick up live.

## Trade-offs we expose (not hide)

- **Marginal-intensity proxy.** When `fossil_pct > 20`, swap grid average
  for an IEA gas-on-margin proxy (490 g/kWh). Conservative — would prefer
  WattTime MOER, blocked behind US-only signup.
- **Renewable discount = 30 %, not zero.** Local wind+solar dominance ≠ a
  certified clean kWh. Interconnector still has fossil on margin.
- **Cross-region transfer surcharge.** Network energy + cold-start cost
  is added back; if the move doesn't pay back, the optimizer keeps the
  job home (and the simulation feed shows that as "no flow").
- **LLM has zero scheduling authority.** It receives the chosen slot and
  the trace and produces a string. Templated fallback if every provider
  fails. No fabricated numbers.

## Rubric mapping

| Pillar                  | Where to look                                                          |
| ----------------------- | ---------------------------------------------------------------------- |
| Problem & Impact (20)   | Simulation tab · twin cumulative-gCO₂ lines · `benchmarks/results.csv` |
| Technical execution (20)| 43 adapters, 115 unit tests, deterministic optimizer, Docker one-shot  |
| Innovation (15)         | Honest accounting (overhead ledger), `/agent/plan` LLM-vs-optimizer    |
| Security & Reliability (10) | All keys optional, silent-skip on failure, no hard-coded secrets   |
| User Experience (15)    | Streamlit · 4 tabs · field-level provenance + `est.` markers           |
| Pitch & Communication (20)  | This page + 5-min demo + audit tab walkthrough                     |

## Run it

```bash
cp .env.example .env       # every key is optional
docker compose up          # API:8000 · Dashboard:8501
```
