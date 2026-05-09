# GreenShift — High-Level Architecture

A carbon-aware workload scheduler. A deterministic optimizer makes decisions; an LLM explains them. This document describes the system: components, calls, contracts, data, deployment.

---

## 1. Architectural principles

Five rules that the rest of the design follows from.

**Decisions are deterministic, explanations are generative.** The Optimizer is pure Python — given the same inputs it returns the same output. The Explanation Agent is an LLM, but it never decides anything; it only narrates the trace the optimizer produced. This split is what makes the system defensible to a senior reviewer: when asked "did an LLM choose this?", the answer is no.

**Cache-first.** Every external API call goes through a SQLite-backed TTL cache. A pre-warm script populates the cache before the demo. Live API calls only happen on cache miss. The system is robust to rate limits and to a flaky conference Wi-Fi.

**Frozen contracts at the boundary.** Three Pydantic models — `JobManifest`, `Decision`, `BudgetStatus` — are agreed once at the start and don't change. Every component reads or writes these shapes; nothing else crosses module boundaries.

**Single backend process, single dashboard process.** The backend is one FastAPI app. The dashboard is a separate Streamlit app that talks to the backend over HTTP. The benchmark is a third process, also over HTTP. No microservices, no message queues, no Kubernetes. Hackathon prototype.

**SQLite is the only data layer.** Cache, decision log, budget store, all in one file. No Postgres, no Redis. One file you can `git diff` if something looks wrong.

---

## 2. System map (ASCII)

```
┌────────────────────────────────────────────────────────────────────────┐
│  CLIENTS                                                               │
│  ┌──────────────────────┐    ┌──────────────────────┐                  │
│  │ Streamlit dashboard  │    │ CLI / curl / benchmark│                  │
│  └──────────┬───────────┘    └──────────┬───────────┘                  │
└─────────────┼────────────────────────────┼─────────────────────────────┘
              │           HTTP             │
              └────────────┬───────────────┘
                           ▼
┌────────────────────────────────────────────┐  ┌──────────────────────┐
│  BACKEND SERVICE  (FastAPI, single process)│  │  EXTERNAL SERVICES   │
│                                            │  │                      │
│  ┌──────────────────────────────────────┐  │  │                      │
│  │ API Gateway   (POST /jobs, GET ...)  │  │  │                      │
│  └──────────────────┬───────────────────┘  │  │                      │
│                     ▼                      │  │                      │
│  ┌──────────────────────────────────────┐  │  │                      │
│  │ Orchestrator    (job lifecycle)      │  │  │                      │
│  └──┬─────────────────┬───────────────┬─┘  │  │                      │
│     ▼                 ▼               ▼    │  │                      │
│  ┌────────┐      ┌─────────┐     ┌────────┐│  │ ┌──────────────────┐ │
│  │Optimizer│      │ Budget  │     │ Agent  │├──┼▶│ OpenAI / Azure   │ │
│  │determin.│      │ enforce │     │  LLM   ││  │ │ explanation LLM  │ │
│  └────┬────┘      └─────────┘     └────────┘│  │ └──────────────────┘ │
│       ▼                                     │  │                      │
│  ┌──────────────────────────────────────┐   │  │ ┌──────────────────┐ │
│  │ Carbon data adapter                  │───┼──┼▶│ ElectricityMaps  │ │
│  └──────────────────────────────────────┘   │  │ └──────────────────┘ │
│  ┌──────────────────────────────────────┐   │  │ ┌──────────────────┐ │
│  │ Curtailment data adapter             │───┼──┼▶│ ENTSO-E          │ │
│  └──────────────────────────────────────┘   │  │ └──────────────────┘ │
│                                             │  │                      │
│  ┌──────────────────────────────────────┐   │  │                      │
│  │ SQLite — cache · decisions · budgets │   │  │                      │
│  └──────────────────────────────────────┘   │  │                      │
└─────────────────────────────────────────────┘  └──────────────────────┘
```

---

## 3. Components

### 3.1 API Gateway

**Responsibility:** HTTP surface. Validates inbound payloads against the frozen Pydantic models and serializes outbound `Decision` and `BudgetStatus` objects. No business logic.

**Public endpoints:** see §5.

**Depends on:** the Orchestrator (function call, in-process).

**Stack:** FastAPI + uvicorn.

### 3.2 Orchestrator

**Responsibility:** the job lifecycle. For each incoming `JobManifest` it:

1. Builds a list of `CandidateSlot` objects — one per (region × hour) up to the deadline.
2. Hydrates each slot with carbon intensity (Carbon Adapter) and curtailment (Curtailment Adapter), going through the cache.
3. Hands the slots to the Optimizer, receives `(best, trace)`.
4. Asks the Budget Service whether the projected gCO₂ fits the team's quota; if not, mutates the response into a refusal.
5. Hands `(best, trace)` to the Explanation Agent, receives `explanation` and `rejected_alternatives`.
6. Writes the decision to the Decision Log.
7. Returns the assembled `Decision`.

**Depends on:** Carbon Adapter, Curtailment Adapter, Optimizer, Agent, Budget Service, Decision Log.

**Stack:** plain async Python.

### 3.3 Optimizer

**Responsibility:** given a hydrated list of candidate slots and a job, pick the best slot and produce the full trace. Pure function, no I/O.

**Math:** for each candidate slot, compute the four cost components — execution, transfer, cold-start, naive-comparator — apply the curtailment bonus when active, sum to a total. The "best" slot minimizes total in `honest` and `curtailment_only` modes; in `naive` mode it minimizes the naive comparator (used to generate the side-by-side waterfall).

**Constants** (documented on the trade-offs slide):
- `NETWORK_KWH_PER_GB = 0.06` — Aslan et al. 2018
- `COLD_START_KWH = 0.01` — fixed assumption
- `GAS_MARGINAL_GCO2_PER_KWH = 490` — IEA gas-on-margin proxy

**Marginal estimator:** `marginal = 490 if fossil_pct > 20 else grid_average`. Documented as an upper bound, not a precise marginal value.

**Depends on:** nothing. Pure function. This is the testable core.

### 3.4 Explanation Agent

**Responsibility:** given the optimizer's structured trace as JSON, produce a 2–3 sentence `explanation` and up to three `rejected_alternatives` entries with one-line reasons each.

**Critical constraint:** the LLM has no scheduling authority. It receives the trace as ground truth and may not invent regions, numbers, or claims. The system prompt enforces this, and the response is parsed against a schema.

**Stack:** OpenAI SDK (or Azure OpenAI), `gpt-4o-mini` or equivalent, `response_format={"type": "json_object"}`.

**Depends on:** OpenAI/Azure OpenAI API.

### 3.5 Budget Service

**Responsibility:** track per-team gCO₂ consumption and enforce policy. Three states:

- **< 85% consumed:** approve.
- **85% – 100% consumed:** approve only if `priority == "high"`; otherwise refuse with a sugges­tion to defer or downgrade.
- **> 100% consumed:** refuse non-high-priority work outright.

Refusals carry a natural-language reason (rendered by the Agent in the same call).

**Depends on:** the budgets table in SQLite.

### 3.6 Carbon data adapter

**Responsibility:** wrap ElectricityMaps. Two operations: current intensity for a zone, 24-hour forecast for a zone. Returns `{carbonIntensity, fossilFuelPercentage}` and a forecast list.

**Caching:** every call goes through the cache layer with `ttl=3600`. The pre-warm script populates the cache before the demo so the live demo never makes a live API call.

**Depends on:** ElectricityMaps API, Cache Layer.

### 3.7 Curtailment data adapter

**Responsibility:** wrap ENTSO-E. Returns an estimated curtailed MWh for a (zone, hour). ENTSO-E doesn't publish curtailment directly for all zones; the adapter uses a heuristic — high renewable generation combined with day-ahead prices at or below zero — to estimate it. The heuristic is documented on the trade-offs slide as an approximation.

**Caching:** historical generation and price series are cached aggressively. Forecast windows refreshed hourly.

**Depends on:** ENTSO-E Transparency Platform, Cache Layer.

### 3.8 Cache layer

**Responsibility:** TTL-keyed key/value store backed by SQLite. Wraps every external fetch. Single function: `cached_fetch(key, ttl_seconds, fetcher_async_callable)` returns from cache if fresh, else fetches, stores, and returns.

**Schema:** see §7.

### 3.9 Decision log

**Responsibility:** immutable audit trail. Every decision (including refusals) gets a row. Used by the dashboard's Trace tab and by the benchmark's reporting.

### 3.10 Streamlit dashboard

**Responsibility:** the human surface. Four tabs:

- **Live Map** — pydeck of Europe, 5 zones colored red→green by current marginal intensity, blue heatmap pulse where curtailment is active.
- **Decision Trace** — table of every candidate slot considered for the most recent job, with execution / transfer / cold-start / curtailment / total columns. Best row highlighted. The Agent's `explanation` shown above the table.
- **Waterfall** — Plotly `go.Waterfall` with five bars: naive_avg → minus_marginal → minus_transfer → minus_coldstart → curtailment_only. The killer slide.
- **Carbon Budget** — allocated / consumed / remaining / projected overrun for each team. Shows the Agent's refusal text when over threshold.

**Depends on:** the backend over HTTP.

### 3.11 Benchmark / simulator

**Responsibility:** offline tool. Generates N synthetic jobs (deterministic seed), runs each through both the naive baseline and the honest optimizer, dumps results to a CSV the waterfall reads from.

**Depends on:** the backend over HTTP.

---

## 4. Request lifecycle: `POST /jobs`

The single most important flow. Walked end-to-end.

```
1.  Client                 → POST /jobs with JobManifest
2.  API Gateway            → validate against Pydantic schema → reject if malformed
3.  Orchestrator           → enumerate (region × hour) candidates up to deadline
4.  Orchestrator           → for each candidate:
                                Carbon Adapter   → cache.get(...) or ElectricityMaps
                                Curtailment Adapter → cache.get(...) or ENTSO-E
5.  Orchestrator           → hand hydrated candidates to Optimizer
6.  Optimizer              → compute components per candidate, return (best, trace)
7.  Orchestrator           → Budget Service: check projected total against team quota
                              if refused → assemble refusal Decision and skip step 8
8.  Orchestrator           → Agent: explain(best, trace) → (explanation, rejected_alternatives)
9.  Orchestrator           → Decision Log: write the full Decision
10. API Gateway            → serialize Decision to JSON → HTTP 200
```

Three properties of this flow worth naming:

- **Steps 5 and 6 are pure.** The optimizer produces the same output for the same inputs, every time. This is what makes scenarios deterministic.
- **Step 8 cannot change steps 5–7.** The agent is downstream of every binding decision. Even if the LLM hallucinates, the chosen region/time/numbers are already committed.
- **Steps 4 and 9 are the only places that touch storage.** Everything else is in-memory.

---

## 5. Public API

Three endpoints. All request/response bodies are the Pydantic models from §6.

### `POST /jobs`

Request: `JobManifest`. Response: `Decision`. Errors:

- `400` — schema validation failed
- `409` — budget refusal (the response body is still a `Decision` with `region=null`, `explanation` describing the refusal)
- `503` — neither cache nor live data available for any candidate slot

### `GET /budgets/{team}`

Response: `BudgetStatus`. No errors expected for known teams; unknown teams `404`.

### `GET /decisions?team={team}&since={iso8601}&limit={n}`

Response: `list[Decision]`. Defaults: `limit=50`, `since=now-24h`. Used by the dashboard's Trace tab and by the benchmark.

---

## 6. Frozen contracts

The three Pydantic models that everything else is written against. These don't change after hour 1.

```python
class Compute(BaseModel):
    cpu: int
    memory_gb: int
    gpu: str | None = None

class JobManifest(BaseModel):
    job_id: str
    deadline: datetime
    compute: Compute
    estimated_kwh: float
    data_size_gb: float = 0
    source_region: str
    allowed_regions: list[str]
    priority: Literal["low", "medium", "high"] = "medium"
    team: str
    mode: Literal["naive", "honest", "curtailment_only"] = "honest"

class CarbonComponents(BaseModel):
    execution_carbon_g: float
    transfer_carbon_g: float
    coldstart_carbon_g: float
    total_carbon_g: float

class RejectedAlternative(BaseModel):
    option: str           # short label, e.g. "Run now in West Europe"
    carbon_g: float
    reason: str           # one-line natural-language reason

class Decision(BaseModel):
    job_id: str
    region: str | None    # null on refusal
    start_time: datetime | None
    components: CarbonComponents
    naive_estimate_g: float
    honest_savings_g: float
    curtailment_active: bool
    budget_remaining_g: float
    explanation: str
    rejected_alternatives: list[RejectedAlternative]

class BudgetStatus(BaseModel):
    team: str
    allocated_g: float
    consumed_g: float
    remaining_g: float
    projected_overrun_pct: float
```

The Optimizer additionally uses two internal types that don't cross the API boundary:

```python
@dataclass
class CandidateSlot:
    region: str
    start_time: datetime
    intensity_g_per_kwh: float
    fossil_pct: float
    curtailment_mwh: float

@dataclass
class CandidateResult:
    slot: CandidateSlot
    execution_g: float
    transfer_g: float
    coldstart_g: float
    total_g: float
    naive_g: float
    curtailment_active: bool
```

---

## 7. Data model (SQLite)

Five tables. One file: `greenshift.db`.

```sql
-- TTL key/value cache used by Carbon and Curtailment adapters
CREATE TABLE cache (
    key       TEXT PRIMARY KEY,
    value     TEXT NOT NULL,           -- JSON-serialized
    stored_at REAL NOT NULL            -- unix ts; TTL checked at read time
);

-- Per-team monthly carbon allocation
CREATE TABLE budgets (
    team             TEXT PRIMARY KEY,
    allocated_g      REAL NOT NULL,
    period_start     TEXT NOT NULL,    -- ISO date
    period_end       TEXT NOT NULL
);

-- Running consumption per team in the current period
CREATE TABLE budget_ledger (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    team         TEXT NOT NULL,
    job_id       TEXT NOT NULL,
    consumed_g   REAL NOT NULL,
    at           TEXT NOT NULL         -- ISO datetime
);

-- Immutable decision audit trail
CREATE TABLE decisions (
    job_id            TEXT PRIMARY KEY,
    team              TEXT NOT NULL,
    decided_at        TEXT NOT NULL,
    region            TEXT,
    start_time        TEXT,
    total_carbon_g    REAL,
    naive_estimate_g  REAL,
    mode              TEXT NOT NULL,
    payload           TEXT NOT NULL    -- full Decision JSON for replay
);

-- Static reference: 5 supported regions and their EIC/EmapsZone codes
CREATE TABLE regions (
    code            TEXT PRIMARY KEY,  -- DE, DK1, ES, RO, FR
    emaps_zone      TEXT NOT NULL,
    entsoe_eic      TEXT NOT NULL,
    display_name    TEXT NOT NULL,
    lat             REAL NOT NULL,
    lng             REAL NOT NULL
);
```

The dashboard reads `decisions` and `budgets` directly via the API. The benchmark reads `decisions` to build the waterfall.

---

## 8. External integrations

Three external dependencies. Each documented with auth, call shape, rate limits, fallback.

### 8.1 ElectricityMaps

**Auth:** `auth-token` header. Free tier from https://api-portal.electricitymaps.com/.

**Calls used:**

```
GET https://api.electricitymap.org/v3/carbon-intensity/latest?zone={zone}
GET https://api.electricitymap.org/v3/carbon-intensity/forecast?zone={zone}
```

Response includes `carbonIntensity` (gCO₂/kWh, average) and `fossilFuelPercentage`. The Optimizer's marginal estimator derives marginal from these two fields.

**Rate limit:** ~50 calls/day per zone on free tier. Aggressive caching plus pre-warm makes this safe.

**Fallback:** the cache holds the last-known value with no expiry on the read side; if the live API fails on refresh, the system serves stale data and logs the staleness.

### 8.2 ENTSO-E Transparency Platform

**Auth:** `securityToken` query parameter. Free, but registration takes 1–3 business days — must be done before hour 0.

**Calls used:** generation by type (`documentType=A75`), day-ahead prices (`documentType=A44`). The `entsoe-py` library wraps both.

**Curtailment estimation:** ENTSO-E publishes explicit curtailment for some zones (`documentType=A76`) but coverage is uneven. The adapter uses a heuristic where exact data is missing: high wind+solar generation plus day-ahead prices at or below zero implies curtailment. Documented as an approximation on the trade-offs slide.

**Rate limit:** generous, but XML responses are large. Cache historical windows aggressively.

**Fallback:** if ENTSO-E is unavailable, the curtailment adapter returns 0 for every slot — the optimizer behaves as if no curtailment is happening, which is a conservative failure mode (savings will be understated, never overstated).

### 8.3 OpenAI / Azure OpenAI

**Auth:** API key in env var. Either provider works; Azure OpenAI signals Microsoft-stack alignment.

**Call shape:**

```
POST /v1/chat/completions
  model:           "gpt-4o-mini"
  response_format: {"type": "json_object"}
  messages:        [system_prompt, user_payload_json]
```

The system prompt constrains the model to use only facts from the trace. The response is parsed against a `{explanation: str, rejected_alternatives: [...]}` schema; malformed responses are retried once, then fall back to a deterministic templated explanation.

**Rate limit:** not a concern at hackathon scale (~100 calls total during development + demo).

**Fallback:** if the LLM is unavailable, render a deterministic templated explanation from the trace ("Selected region X at time T because total carbon Y < alternative Z"). Less elegant but still correct.

---

## 9. Tech stack rationale

| Layer | Choice | Rationale |
|---|---|---|
| API | FastAPI | Pydantic-native, async, autogenerated OpenAPI schema. Zero ceremony. |
| HTTP client | httpx | Async-first. Drop-in for both adapters. |
| Storage | SQLite + SQLAlchemy/aiosqlite | One file, no server. Sufficient for a 24h prototype and for a single-laptop demo. |
| Optimization | Greedy Python | 5 zones × 48 hours = 240 candidates. MILP is overkill; greedy is fine and easy to explain. |
| LLM | OpenAI SDK (or Azure) | Tool calling + JSON mode are mature. `gpt-4o-mini` is fast enough for live demo. |
| Dashboard | Streamlit + pydeck + Plotly | Streamlit is ~3× faster to build than React for dashboards. Plotly's `go.Waterfall` is the killer slide. |
| Curtailment data | `entsoe-py` | Wraps the ENTSO-E XML API, returns pandas. Skips a half-day of XML parsing. |
| Deployment | localhost | No deployment. The demo runs on a laptop with a projector cable. |

---

## 10. Deployment topology

Three processes on one laptop.

```
Process 1: uvicorn api.main:app --port 8000
Process 2: streamlit run dashboard/app.py --server.port 8501
Process 3 (only when generating numbers): python scripts/run_benchmark.py
```

Process 1 owns the SQLite file. Processes 2 and 3 talk to Process 1 over `localhost:8000`. No reverse proxy, no Docker, no cloud.

For the demo: Process 1 and Process 2 are running before the team takes the stage. Process 3 ran earlier during integration testing — its CSV output sits in `benchmarks/results.csv` and is what the waterfall tab reads on startup.

---

## 11. What's intentionally missing

So the boundaries are explicit:

- **No real workload execution.** The system schedules and explains; it doesn't spin up VMs. Adding Azure SDK calls is on the roadmap.
- **No retry logic.** A failed `POST /jobs` returns 500 and the dashboard shows the error. Adding exponential backoff is straightforward post-hackathon.
- **No auth.** Hardcoded teams, no users, no API keys on the dashboard side. The hackathon prototype trusts its caller.
- **No streaming.** The Agent waits for the LLM's full JSON response before the API replies. Could be SSE'd later.
- **No monitoring.** Logs go to stdout. Production would add structured logging and a metrics endpoint.

---

## 12. Roadmap

Beyond 24 hours, in priority order:

1. **Real Azure execution** via the Azure SDK (today the system simulates).
2. **True marginal intensity** via paid ElectricityMaps tier or WattTime — replaces the gas-on-margin proxy.
3. **Learning loop:** train per-team weights for the multi-objective scoring on historical decisions.
4. **Kubernetes CRD:** `CarbonAwareJob` resource so K8s schedulers can call the optimizer.
5. **Multi-cloud:** plug in AWS and GCP via the Carbon Aware SDK adapter pattern.
6. **VS Code extension:** submit jobs from the IDE without leaving the editor.

---

*Architecture document only. Component implementations, request handlers, and dashboard tabs are derived from the contracts above.*
