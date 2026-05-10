# GreenShift HTTP API Reference

Every HTTP endpoint exposed by the `api/main.py` FastAPI gateway. The
gateway is intentionally thin: it validates inbound payloads, serializes
responses, and delegates to the orchestrator, optimizer, budget,
decisions, load, and live modules.

For domain models see [`contracts.md`](contracts.md). For the optimizer
modes referenced by `POST /jobs` see [`optimizer.md`](optimizer.md). For
an end-to-end picture see [`architecture.md`](architecture.md) and
[`adapters.md`](adapters.md). Base URL in examples:
`http://localhost:8000`. All bodies are JSON.

## Endpoints at a glance

| Method | Path              | Purpose                                  |
| ------ | ----------------- | ---------------------------------------- |
| GET    | `/healthz`        | Liveness probe                           |
| POST   | `/jobs`           | Submit a `JobManifest`, get a `Decision` |
| GET    | `/budgets/{team}` | Current budget allocation / consumption  |
| GET    | `/decisions`      | Query the immutable decision log         |
| GET    | `/load`           | Per-region simulated fleet utilization   |
| GET    | `/live`           | Current-hour energy-map snapshot         |
| GET    | `/live/{region}`  | Single-region projection of `/live`      |
| GET    | `/sustainability` | Per-region sustainability projection (water, carbon, embodied, e-waste, air, community, badges) |
| GET    | `/sustainability/{region}` | Single-region projection of `/sustainability` |
| GET    | `/simulation/state` | Current simulator state (running, interval, pair counts) |
| POST   | `/simulation/start` | Start the in-process baseline-vs-GreenShift traffic simulator |
| POST   | `/simulation/stop`  | Stop the simulator |
| GET    | `/simulation/pairs` | Aggregated baseline / GreenShift decision pairs (no LLM) |
| GET    | `/simulation/insights` | Pairs + LLM-generated narrative for the dashboard |
| POST   | `/agent/plan`     | Sandboxed LLM-as-planner vs optimizer comparison |
| GET    | `/openapi.json`   | Auto-generated OpenAPI 3 schema          |
| GET    | `/docs`           | Auto-generated Swagger UI                |

---

## `GET /healthz`

Liveness probe. Returns immediately without touching the database,
adapters, or LLM. Intended for container orchestrators and uptime
monitoring.

### Response

Status `200 OK`. Body: `{"status": "ok"}`.

### curl

```bash
curl -s http://localhost:8000/healthz
```

### httpx (async)

```python
import httpx

async with httpx.AsyncClient(base_url="http://localhost:8000") as client:
    r = await client.get("/healthz")
    r.raise_for_status()
    print(r.json())  # {"status": "ok"}
```

---

## `POST /jobs`

Submit a `JobManifest`. Triggers the full orchestrator pipeline:

1. Enumerate `(region, hour)` candidate slots up to the deadline (capped at
   240 slots / 48 hours per region by `api/orchestrator.py`).
2. Hydrate every slot through every adapter in `api/adapters/__init__.py`.
3. Run `optimizer.optimize(candidates, job, region_load=...)`.
4. Check the team budget (may raise `BudgetRefusal` — see below).
5. Generate the explanation via the LLM provider chain (`api/agent.py`).
6. Persist the result (`api/decisions.py`) and debit the budget
   (`api/budget.py`).

### Request shape

`JobManifest` from `api/contracts.py`:

```json
{
  "job_id": "train-recsys-2026-05-09",
  "deadline": "2026-05-10T18:00:00Z",
  "compute": {"cpu": 8, "memory_gb": 32, "gpu": "A100"},
  "estimated_kwh": 45.0, "data_size_gb": 12.0,
  "source_region": "DE",
  "allowed_regions": ["DE", "FR", "ES", "GB", "DK1", "NO2"],
  "priority": "medium", "team": "acme-research", "mode": "honest"
}
```

Field notes:

- `mode` is one of `"naive"`, `"honest"`, `"curtailment_only"`,
  `"negative_price"`. See the table below and [`optimizer.md`](optimizer.md).
- `priority` is `"low"`, `"medium"`, or `"high"`. Only `"high"` jobs may
  consume budget once the team is past 85% utilization.
- `deadline` accepts any ISO-8601 datetime; naive datetimes are coerced
  to UTC.
- `data_size_gb` defaults to `0`; multiplied by `NETWORK_KWH_PER_GB`
  for cross-region runs.

### Mode values

| Mode               | Selection rule                                                          |
| ------------------ | ----------------------------------------------------------------------- |
| `naive`            | Minimize raw grid-average estimate. No marginal correction. Strawman.   |
| `honest`           | Marginal estimator + transfer/coldstart + renewable-share discount.     |
| `curtailment_only` | Hard filter to renewable-rich slots.                                    |
| `negative_price`   | Hard filter to slots where the day-ahead market clears below zero.      |

`curtailment_only` and `negative_price` fall back to the global minimum
if no slot satisfies their hard filter, so the endpoint always returns
a decision. See [`optimizer.md`](optimizer.md) for the selection logic.

### Response shape

`Decision` from `api/contracts.py`:

```json
{
  "job_id": "train-recsys-2026-05-09",
  "region": "FR", "start_time": "2026-05-10T03:00:00Z",
  "components": {"execution_carbon_g": 1080.0, "transfer_carbon_g": 57.6,
                 "coldstart_carbon_g": 0.96, "total_carbon_g": 1138.56},
  "naive_estimate_g": 18000.0, "honest_savings_g": 16861.44,
  "curtailment_active": true, "budget_remaining_g": 488861.44,
  "explanation": "Selected FR at 2026-05-10T03:00:00+00:00: low fossil share. DE rejected (~6500 g) — fossil_pct >50%.",
  "rejected_alternatives": [
    {"option": "DE @ 2026-05-09T13:00:00+00:00", "carbon_g": 6500.0,
     "reason": "+5361 gCO2 vs best — fossil_pct over 50%"}
  ]
}
```

Field notes:

- `region` is `null` only on a budget refusal; `start_time` likewise.
- `naive_estimate_g` is `max(naive_g)` across the trace.
  `honest_savings_g = naive_estimate_g - total_carbon_g` — the number
  plotted on the waterfall slide.
- `curtailment_active` is `true` if the legacy `curtailment_mwh` signal
  or the wind+solar-share heuristic was true on the chosen slot.
- `budget_remaining_g` is the post-debit headroom.
- `explanation` comes from the LLM provider chain (`api/agent.py`); see
  [`agent.md`](agent.md). Falls through to a deterministic template if
  every provider misses.
- `rejected_alternatives` is capped at 3 and may be empty.

### Status codes

| Status | When                                                                       |
| ------ | -------------------------------------------------------------------------- |
| `200`  | A decision was produced (including budget refusals — see below).           |
| `422`  | The `JobManifest` failed Pydantic validation.                              |
| `503`  | No candidate slot could be hydrated (e.g. all of `allowed_regions` unknown). |

### Why budget refusals are 200, not 4xx

A budget refusal is a *successful* business outcome of the scheduling
pipeline: GreenShift considered the request, looked at the team's
remaining headroom, and chose to defer. The orchestrator wraps this in
a `Decision` with `region=None`, an `explanation` describing the refusal,
and `budget_remaining_g` set so the client can display headroom.
Returning 4xx would force every client to special-case the refusal path;
instead, the response shape is uniform and the client checks
`region is None`. The refusal is still written to the decision log so
dashboards can plot deferral pressure over time.

### curl

```bash
curl -s -X POST http://localhost:8000/jobs -H 'content-type: application/json' -d '{
  "job_id": "train-recsys-2026-05-09", "deadline": "2026-05-10T18:00:00Z",
  "compute": {"cpu": 8, "memory_gb": 32, "gpu": "A100"},
  "estimated_kwh": 45.0, "data_size_gb": 12.0,
  "source_region": "DE",
  "allowed_regions": ["DE","FR","ES","GB","DK1","NO2"],
  "priority": "medium", "team": "acme-research", "mode": "honest"
}'
```

### httpx (async)

```python
import httpx

job = {
    "job_id": "train-recsys-2026-05-09",
    "deadline": "2026-05-10T18:00:00Z",
    "compute": {"cpu": 8, "memory_gb": 32, "gpu": "A100"},
    "estimated_kwh": 45.0, "data_size_gb": 12.0,
    "source_region": "DE",
    "allowed_regions": ["DE", "FR", "ES", "GB", "DK1", "NO2"],
    "priority": "medium", "team": "acme-research", "mode": "honest",
}

async with httpx.AsyncClient(base_url="http://localhost:8000", timeout=30) as client:
    r = await client.post("/jobs", json=job)
    r.raise_for_status()
    decision = r.json()
    if decision["region"] is None:
        print("Refused:", decision["explanation"])
    else:
        print("Run", decision["region"], "at", decision["start_time"])
```

---

## `GET /budgets/{team}`

Return the current `BudgetStatus`. Computed as `allocated_g -
SUM(consumed_g)` from the `budgets` and `budget_ledger` tables.

### Response shape

`BudgetStatus`:

```json
{
  "team": "acme-research",
  "allocated_g": 500000.0, "consumed_g": 11138.56,
  "remaining_g": 488861.44, "projected_overrun_pct": 0.0
}
```

`projected_overrun_pct` is `(consumed - allocated) / allocated * 100`,
clamped to `0` when consumption is below allocation.

### Status codes

| Status | When                            |
| ------ | ------------------------------- |
| `200`  | Team exists.                    |
| `404`  | No row in the `budgets` table.  |

### curl

```bash
curl -s http://localhost:8000/budgets/acme-research
```

### httpx

```python
import httpx

async with httpx.AsyncClient(base_url="http://localhost:8000") as client:
    r = await client.get("/budgets/acme-research")
    if r.status_code == 404:
        print("Unknown team")
    else:
        r.raise_for_status()
        b = r.json()
        print(f"{b['remaining_g']:.0f} g remaining of {b['allocated_g']:.0f}")
```

---

## `GET /decisions`

Query the immutable decision log. Returns the most recent decisions in
descending `decided_at` order.

### Query parameters

| Param   | Type            | Default                | Notes                                                |
| ------- | --------------- | ---------------------- | ---------------------------------------------------- |
| `team`  | string          | (all teams)            | Filter by `team`.                                    |
| `since` | datetime ISO-8601 | last 24h              | Lower bound on `decided_at`.                          |
| `limit` | int (1..1000)   | `50`                   | Hard cap to keep the dashboard query bounded.        |

### Response shape

A JSON array of `Decision` objects (same shape as `POST /jobs` returns).

### Status codes

| Status | When                                              |
| ------ | ------------------------------------------------- |
| `200`  | Always, even when the result set is empty.        |
| `422`  | `limit` outside `[1, 1000]` (FastAPI validation). |

### curl

```bash
curl -s 'http://localhost:8000/decisions?team=acme-research&limit=10'
curl -s --get http://localhost:8000/decisions \
  --data-urlencode 'since=2026-05-09T00:00:00Z' \
  --data-urlencode 'limit=200'
```

### httpx

```python
import httpx
from datetime import datetime, timedelta, timezone

since = (datetime.now(timezone.utc) - timedelta(hours=6)).isoformat()
async with httpx.AsyncClient(base_url="http://localhost:8000") as client:
    r = await client.get("/decisions",
        params={"team": "acme-research", "since": since, "limit": 100})
    r.raise_for_status()
    for d in r.json():
        print(d["job_id"], d["region"], d["components"]["total_carbon_g"])
```

---

## `GET /load`

Per-region utilization snapshot for the simulated server fleet. The
optimizer reads this map at every `POST /jobs` to bias placement away from
saturated regions; this endpoint exposes the same data for the LB
simulator dashboard.

### Response shape

```json
{
  "regions": [
    {"region": "DE", "active": 18, "capacity": 32, "utilization": 0.5625},
    {"region": "FR", "active": 7,  "capacity": 32, "utilization": 0.21875}
  ],
  "total_active": 25, "total_capacity": 64, "fleet_utilization": 0.39
}
```

`fleet_utilization = total_active / total_capacity`, or `0.0` when
capacity is zero. Each `regions` row is the dict form of the
`load.LoadSnapshot` records owned by `api/load.py`.

### Status codes

| Status | When        |
| ------ | ----------- |
| `200`  | Always.     |

### curl

```bash
curl -s http://localhost:8000/load
```

### httpx

```python
import httpx

async with httpx.AsyncClient(base_url="http://localhost:8000") as client:
    r = await client.get("/load")
    r.raise_for_status()
    snap = r.json()
    print(f"fleet at {snap['fleet_utilization']:.0%}")
    for row in snap["regions"]:
        print(f"  {row['region']:5s} {row['active']:3d}/{row['capacity']:3d}")
```


---

## `GET /live`

Current-hour energy-map snapshot. For every region in `regions.json`,
GreenShift constructs a single `CandidateSlot(region, now-floor-hour)`,
runs it through the entire adapter chain from
`api/adapters/__init__.py:all_adapters()`, and projects the result into a
`LiveRegionState`. The endpoint returns the full bundle in one payload.

### Caching

The response is cached in-memory for **60 seconds** behind an
`asyncio.Lock` with a double-checked read — concurrent `/live` (or
`/live/{region}`) callers within the TTL share one hydration pass.
Independent of the per-adapter SQLite cache that absorbs cross-process
repeats. See [`live.md`](live.md).

### Response shape

`LiveSnapshot`. Each entry in `regions` is a full `LiveRegionState`
record (see [`contracts.md`](contracts.md) and [`live.md`](live.md)).
Abridged:

```json
{
  "fetched_at": "2026-05-09T13:00:42.118Z",
  "regions": [
    {
      "region": "DE", "display_name": "Germany",
      "lat": 51.1657, "lng": 10.4515,
      "as_of": "2026-05-09T13:00:00Z",
      "intensity_g_per_kwh": 312.4, "intensity_source": "electricitymaps",
      "fossil_pct": 38.2, "stale": false,
      "day_ahead_price_eur_per_mwh": 78.4, "is_negative_price": false,
      "wind_mw": 7800, "solar_mw": 4100, "total_generation_mw": 23800,
      "renewable_share_pct": 50.0,
      "weather_narrative": "Light winds, partly cloudy.",
      "weather_source": "open-meteo",
      "subregion_intensity": {"50Hertz": 280, "Amprion": 320, "TenneT": 305, "TransnetBW": 340}
    }
  ]
}
```

### Status codes

| Status | When                                              |
| ------ | ------------------------------------------------- |
| `200`  | Always (adapters silent-skip and `stale=true`).   |

### curl

```bash
curl -s http://localhost:8000/live | jq '.regions[] | {region, intensity_g_per_kwh, renewable_share_pct}'
```

### httpx

```python
import httpx

async with httpx.AsyncClient(base_url="http://localhost:8000", timeout=10) as client:
    r = await client.get("/live")
    r.raise_for_status()
    for region in r.json()["regions"]:
        print(region["region"], f"{region['intensity_g_per_kwh']:6.1f} g/kWh",
              f"{region['renewable_share_pct']:5.1f}% renewable")
```

---

## `GET /live/{region}`

Single-region projection of `/live`. Internally calls the same cached
`live.snapshot()` then filters to one region — so calling
`/live/{region_a}` followed by `/live/{region_b}` within 60s reuses one
hydration pass.

### Path parameters

| Param    | Type   | Notes                                               |
| -------- | ------ | --------------------------------------------------- |
| `region` | string | Region code from `regions.json` (e.g. `DE`, `GB`).  |

### Response shape

A single `LiveRegionState` (see `/live` example above for the field
inventory).

### Status codes

| Status | When                                       |
| ------ | ------------------------------------------ |
| `200`  | Region exists.                             |
| `404`  | Region not present in the snapshot bundle. |

### curl

```bash
curl -s http://localhost:8000/live/DE
curl -s http://localhost:8000/live/GB
```

### httpx

```python
import httpx

async with httpx.AsyncClient(base_url="http://localhost:8000") as client:
    r = await client.get("/live/GB")
    if r.status_code == 404:
        print("Unknown region")
    else:
        r.raise_for_status()
        gb = r.json()
        print("GB:", gb["intensity_g_per_kwh"], "g/kWh", f"({gb['intensity_index']})")
```

---

## Simulation endpoints — `/simulation/*`

The simulator is an in-process traffic generator (`api/simulator.py`) that
fires synthetic jobs at the orchestrator twice per cycle: once via
`mode="baseline"` (the carbon-blind LB strawman, default strategy
`source_pin`) and once via `mode="honest"` (GreenShift). Both lanes share
the same hydrated candidate pool, so the only thing that differs is which
slot each policy picks. Job-id pairing uses suffixes: `…-base` and `…-gs`.

The simulator **auto-starts** at backend boot unless
`GREENSHIFT_AUTO_SIMULATE=0` is set in the environment. Its tick interval
defaults to 10s and is configurable via `GREENSHIFT_SIM_INTERVAL_S`.

### `GET /simulation/state`

Returns whether the simulator is running, its tick interval, and how many
pairs have been written since boot. Cheap; safe to poll.

```bash
curl -s http://localhost:8000/simulation/state | jq
```

### `POST /simulation/start`

Idempotent — returns the same shape as `/simulation/state`. Optional
`interval_s` query parameter overrides the tick rate.

```bash
curl -X POST 'http://localhost:8000/simulation/start?interval_s=5'
```

### `POST /simulation/stop`

Stops the background task. The decision log is preserved.

### `GET /simulation/pairs`

Aggregated baseline / GreenShift decision pairs over the last `hours`
window (default 6, max 72). No LLM call — fast enough for sub-second
dashboard polling. The response carries:

- `aggregate` — totals, per-region splits, overhead ledger, and the
  `net_saved_total_g` headline (savings *after* subtracting GreenShift's
  pipeline overhead).
- `pairs` — up to `limit` recent pairs (default 50, max 500), each with
  baseline/GreenShift regions, totals, overhead, and the full pipeline
  trace for the most recent pair so the dashboard can render it.

```bash
curl -s 'http://localhost:8000/simulation/pairs?hours=6&limit=50' | jq '.aggregate.net_saved_total_g'
```

### `GET /simulation/insights`

Same shape as `/simulation/pairs` but also runs the LLM provider chain
(`api/insights.py`) over the aggregate to produce a 1-sentence headline
plus three bullet observations. At least one bullet is required to
address overhead so the narration can't gloss over GreenShift's own
cost.

The endpoint is idempotent but does call the LLM, so it's slower (use
`/simulation/pairs` for tight polling and `/simulation/insights` only
when refreshing the narrative panel).

```bash
curl -s 'http://localhost:8000/simulation/insights?hours=6' | jq '.narrative'
```

---

## `POST /agent/plan`

Sandboxed comparison endpoint. Hands a batch of `JobManifest`s to an
LLM-as-planner with read-only tools (`list_zones`, `forecast`,
`what_would_optimizer_do`, `score_plan`). The agent's proposed assignments
are then re-scored with **the same `optimizer.score_slot` function** that
the production path uses, so the optimizer-vs-agent comparison is honest:
both lanes see the same hydrated candidates, both use the same scorer,
only the policy differs.

Critical invariants (enforced in `api/sandbox.py` and `api/agent_planner.py`):

- **No writes.** No decision row, no budget debit, no load-fleet
  dispatch. The endpoint returns a comparison object only.
- **Same scorer for both lanes** — the agent cannot claim savings the
  optimizer's own math doesn't agree with.
- **Disqualification on incomplete plans.** If the agent leaves any job
  unassigned, returns malformed JSON, or hits per-job validation errors
  (missing region, deadline violation, unknown slot key), the comparison
  reports `winner = "optimizer (<reason>)"` with `savings_g = 0`.
  Otherwise an agent could "win" by intentionally producing 0 g malformed
  entries.

### Request shape

```json
{
  "jobs": [
    { "job_id": "agent-1", "deadline": "2026-05-11T18:00:00Z", "compute": {"cpu": 8, "memory_gb": 32, "gpu": "A100"},
      "estimated_kwh": 50.0, "data_size_gb": 12.0, "source_region": "DE",
      "allowed_regions": ["DE","FR","ES","GB","DK1","NO2"],
      "team": "acme-research", "mode": "honest" }
  ]
}
```

`jobs` is required; minimum 1, maximum 20 entries per batch.

### Query parameters

| Param           | Type | Default | Notes |
| --------------- | ---- | ------- | ----- |
| `include_trace` | bool | `false` | When true, also returns the agent's full tool-call transcript. |

### Response shape

```json
{
  "world": {
    "regions": ["DE", "FR", "ES", "GB", "DK1", "NO2"],
    "slots": 288,
    "hydrate_ms": 1840.7,
    "adapter_count": 43,
    "now_floor": "2026-05-10T15:00:00+00:00",
    "max_deadline": "2026-05-11T18:00:00+00:00"
  },
  "optimizer": {
    "total_g": 4521.2, "naive_total_g": 18843.4,
    "per_job": [{"job_id": "agent-1", "region": "FR", "start_time": "...", "total_g": 4521.2}],
    "unassigned": [], "errors": []
  },
  "agent": {
    "status": "ok", "iterations": 4, "provider": "gemini",
    "rationale": "Picked FR for low fossil share; ES is wind-rich but cross-region overhead pushes it up.",
    "total_g": 4540.8, "naive_total_g": 18843.4,
    "per_job": [...],
    "unassigned": [], "errors": []
  },
  "comparison": {
    "fully_assigned": true,
    "disqualifier": "",
    "savings_g": -19.6,
    "savings_pct": -0.43,
    "winner": "optimizer"
  },
  "tool_calls": null
}
```

### Status codes

| Status | When                                                              |
| ------ | ----------------------------------------------------------------- |
| `200`  | Comparison produced (including disqualified plans).               |
| `422`  | Request body failed Pydantic validation (e.g. `jobs` length).     |
| `503`  | World could not be hydrated (e.g. all `allowed_regions` unknown). |

### curl

```bash
curl -X POST http://localhost:8000/agent/plan?include_trace=true \
  -H 'content-type: application/json' \
  -d '{ "jobs": [ ... ] }' | jq '.comparison'
```

The `scripts/run_agent_benchmark.py` harness drives this endpoint over
a deterministic batch and writes a CSV the dashboard's agent panel
reads.

---

## `GET /openapi.json` and `GET /docs`

Auto-generated by FastAPI from the handler type hints:

- `GET /openapi.json` — full OpenAPI 3 schema (codegen-friendly).
- `GET /docs` — Swagger UI with "Try it out" support.

Neither is rate-limited or authenticated; put an API gateway in front
in production.

```bash
curl -s http://localhost:8000/openapi.json | jq '.paths | keys'
```

---

## `GET /sustainability`

Per-region sustainability projection: water, carbon, electricity,
embodied emissions, e-waste, air quality, community impact, and operator
+ regulatory badges. Aggregates ~40 government, agency, NGO and operator
data sources (see [`sustainability-sources.md`](sustainability-sources.md)
for the full catalog and [`adapters.md`](adapters.md) for which adapters
write which fields).

Implementation lives in `api/sustainability.py`. It uses the same 60-second
in-memory TTL cache pattern as `/live` — concurrent requests within a
window share one hydration pass.

### Response shape

A `SustainabilitySnapshot` (see [`contracts.md`](contracts.md#sustainabilitysnapshot)):

```json
{
  "fetched_at": "2026-05-09T20:00:00+00:00",
  "regions": [
    {
      "region": "DE",
      "display_name": "Germany",
      "lat": 52.52, "lng": 13.40,
      "as_of": "2026-05-09T20:00:00+00:00",
      "grid_intensity_g_per_kwh": 347.0,
      "grid_intensity_source": "electricitymaps",
      "grid_intensity_annual_g_per_kwh": 380.0,
      "fossil_pct": 0.0,
      "renewable_share_pct": 52.0,
      "country_renewable_share_pct": 49.0,
      "regional_emissions_inventory_mt": 250.0,
      "water_stress_score": 2.4,
      "water_stress_label": "medium-high",
      "drought_status": "abnormally_dry",
      "air_quality_pm25_ug_m3": 11.0,
      "air_quality_aqi": 38,
      "air_quality_source": "openaq",
      "community_burden_percentile": 42.0,
      "ewaste_recycling_pct": 41.0,
      "ewaste_kg_per_capita": 19.4,
      "embodied_kgco2e_reference_server": 1850.0,
      "embodied_source": "boavizta",
      "operator_targets": ["RE100", "SBTi 1.5C"],
      "regulatory_disclosures": ["EU 2024/1364", "EnEfG"],
      "eu_coc_participant": true,
      "cndcp_signatory": true,
      "attributions": ["Electricity Maps", "Boavizta", "WRI Aqueduct", "..."]
    }
  ],
  "methodology": [
    "Carbon: live grid intensity per ISO 30134-8 CER definition; ...",
    "Water: WRI Aqueduct 4.0 BWS score + ISO 14046 footprint references.",
    "..."
  ],
  "sources": ["Electricity Maps", "NESO UK Carbon Intensity API ...", "..."]
}
```

Every field is optional except identity, lat/lng, `as_of`, and the live
grid-intensity pair (`grid_intensity_g_per_kwh` + `grid_intensity_source`).
Adapters that lack a key or fail upstream simply leave their field at the
default — the response always returns one entry per region.

### Status codes

- `200 OK` — always, even when most adapters silent-skipped.

### curl

```bash
curl -s http://localhost:8000/sustainability | jq '.regions[] | {region, grid_intensity_g_per_kwh, water_stress_label, ewaste_recycling_pct}'
```

### httpx (async)

```python
import httpx
async with httpx.AsyncClient() as c:
    r = await c.get("http://localhost:8000/sustainability")
snapshot = r.json()
for region in snapshot["regions"]:
    print(region["region"], region["grid_intensity_g_per_kwh"])
```

---

## `GET /sustainability/{region}`

Single-region projection. Shares the same cache as `/sustainability` —
the first request hydrates, the rest read from the bundle for the next
60 seconds.

### Status codes

- `200 OK` — region exists.
- `404 Not Found` — region not in `regions.json`.

### curl

```bash
curl -s http://localhost:8000/sustainability/DE | jq
```

---

## See also

- [`optimizer.md`](optimizer.md) — scoring core for `POST /jobs`.
- [`agent.md`](agent.md) — LLM chain producing `Decision.explanation`.
- [`live.md`](live.md) — `/live` and `/live/{region}` internals.
- [`contracts.md`](contracts.md) — field-by-field model definitions.
- [`adapters.md`](adapters.md) — data sources hydrating `CandidateSlot`.
- [`sustainability-sources.md`](sustainability-sources.md) — full catalog of sustainability data sources.
- [`architecture.md`](architecture.md) — system-level diagram.
