# Operations

How to run a demo and keep the system healthy. For setup mechanics see
[`./setup.md`](./setup.md); for architecture see
[`./architecture.md`](./architecture.md); for the end-user how-to see
[`../HOW_TO_USE.md`](../HOW_TO_USE.md).

## Demo runbook

### T-30 minutes: prewarm

```bash
python scripts/prewarm_cache.py
```

This walks 27 adapters against a 20-region x 48-hour candidate grid
(960 slots). It writes to the per-adapter SQLite TTL cache. Re-running
is idempotent — second runs read entirely from cache.

Why 30 minutes ahead: carbon and price TTLs are ~1 hour, free-tier
rate limits (Gemini 15 RPM, OpenWeatherMap 60 RPM, Visual Crossing
1k/day) are absorbed by the cache, and `/live` lands sub-100ms when
warm. A `0/M` line for a single adapter is not a blocker — silent-skip
protects the optimizer.

### T-5 minutes: confirm coverage

```bash
curl http://localhost:8000/live | jq
```

Visually scan: every region should have a non-default
`intensity_source`. The expected sources by region in a healthy
zero-key configuration:

| Region        | Expected `intensity_source`                                          |
|---------------|----------------------------------------------------------------------|
| `GB`          | `uk_carbon_intensity`                                                |
| `DK1`         | `energinet`                                                          |
| `FR`          | `rte_eco2mix`                                                        |
| `US-CAL`      | `caiso` (or `eia` if `EIA_API_KEY` is set)                           |
| `NO2`         | `statnett` (hydro-floor) or `electricitymaps` if forecast reaches    |
| Other EU      | `electricitymaps` for the paid zone, `fallback` for the rest         |
| Other US      | `eia` if `EIA_API_KEY` is set, otherwise `fallback`                  |

The dashboard tile color ramp uses `renewable_share_pct`; a row at
`fallback` will show as gray rather than green/red. That's acceptable
for tiles you don't plan to talk about — but if your demo highlights
DE, ES, or RO and one of them is showing `fallback`, double-check
your `ELECTRICITYMAPS_TOKEN` zone or set `EIA_API_KEY` for the US
backstops.

Also visually scan the dashboard. Expected:

- Dashboard map renders with one tile per region.
- Sparkline tabs show recent decisions.
- The fleet load tab shows per-region capacity, queue depth, latency.

### During the demo: scenarios

```bash
python scripts/scenarios.py
```

Submits four canned jobs in sequence. Each scenario demonstrates a
different optimizer mode. The scenarios are defined in
`scripts/scenarios.py::SCENARIOS`.

| #  | Mode               | What it shows                                                                                                                                |
|----|--------------------|----------------------------------------------------------------------------------------------------------------------------------------------|
| 1  | `naive`            | The strawman baseline. Picks the slot with the lowest `naive_g` (raw grid average x kWh). No marginal correction, no transfer cost, no cold-start. |
| 2  | `honest`           | The default. Marginal estimator + transfer + cold-start; soft renewable discount when `wind+solar > 50%` of generation mix. Compare against scenario 1 to see the savings on the waterfall. |
| 3  | `curtailment_only` | Forces the optimizer to only consider slots with high renewable share (low fossil + non-zero wind+solar). Falls back to global min if no slot passes. |
| 4  | `negative_price`   | The pitch. Forces a slot where the wholesale market clears below zero. Treats execution carbon as zero — generators were paying consumers to take that kWh, so no other consumer was being displaced. |

Run a single scenario:

```bash
python scripts/scenarios.py --only 4
```

The output for each scenario is the same JSON the dashboard's Trace
tab will display: region, start time, total carbon (g), naive
estimate (g), savings (g), curtailment flag, explanation string.

### The headline: `negative_price`

This is the demo moment. With a 36-hour deadline, the optimizer has
240 candidate slots (20 regions x 12 hours per region, capped at the
global 240 limit; in practice 5 regions x 48 hours = 240). Tomorrow
midday in DE / ES / FR often has a negative-price hour because solar
peaks and the wholesale day-ahead market clears below zero. EnergyCharts
flags those slots with `is_negative_price = True`.

The `negative_price` mode applies a hard filter: only slots with
`is_negative_price` are eligible. Among those, pick the lowest
`total_g`. Critically, the optimizer's `score_slot` function treats
execution carbon as **zero** in those slots:

```python
if slot.is_negative_price:
    # Generators are paying consumers to take it; no displacement effect.
    execution_g = 0.0
```

This is the central narrative: a job in a negative-price slot is not
displacing any other consumer's load, because there is no other
consumer in the market. Transfer + cold-start are still charged
honestly when crossing regions. So the reported `total_g` is just the
data-movement carbon — typically tiny.

Transfer carbon (when the slot is in a different region than
`source_region`):

```python
transfer_g = data_size_gb * NETWORK_KWH_PER_GB * intensity   # 0.06 kWh/GB (Aslan 2018)
coldstart_g = COLD_START_KWH * intensity                     # 0.01 kWh
```

The pitch slide compares scenario 4's total against scenario 1's
naive grid-average-times-kWh. The waterfall shows the gap.

If the scenario falls back to the unfiltered minimum (no negative-price
slot found in the 240-slot grid), the `Decision`'s
`negative_price_active` will be `False`. That can happen overnight or
in seasons where solar curtailment isn't biting. Re-run with a longer
deadline (`deadline_hours: 48` in `scripts/scenarios.py`) or wait
until a midday window.

## Reading the prewarm coverage report

A healthy run prints one line per adapter in the form
`<name>: ok (N/M populated)`, ending with a summary line:

```
prewarm: 960 slots across 20 regions, 48h horizon
            electricitymaps: ok (48/960 populated)
       uk_carbon_intensity: ok (48/960 populated)
                 energinet: ok (48/960 populated)
             energy_charts: ok (240/960 populated)
                       ...
               nasa_power: ok (0/960 populated)
summary: 12 negative-price slots, 87 low-price slots, 720 carbon-fallback slots in the next 48h
```

How to read it:

- **Pinned adapters** (NESO, Energinet, RTE, SMARD, REE, CAISO,
  Statnett) populate ~48 slots each — they only mutate one region
  (1 region x 48 hours = 48).
- **EU/US-wide adapters** (EnergyCharts, ENTSO-E, EIA) populate
  ~240 slots: 5 zones x 48 hours.
- **Open-Meteo** populates `960/960` because it covers every region's
  lat/lng with no auth.
- **Climate TRACE** at `0/960` is expected — the v6 endpoint 404s.
- **GCP / Hetzner / Vast / RunPod / Lambda Labs / Visual Crossing /
  OpenWeatherMap / Tomorrow.io / NASA POWER** at `0/960` is expected
  without the corresponding env var (NASA POWER is a tail-fallback
  that only fills weather fields nobody else covered).
- **`negative-price slots`** in the summary is the count scenario 4
  will draw from. 5+ is a good demo; 0 means re-prewarm later or
  extend the deadline.

When a previously-working adapter shows `0/N`: env var was unset, the
provider rate-limited you, or upstream is down. Silent-skip protects
the demo in all three cases.

## Fleet simulator (`api/load.py`)

The dashboard's load tab reads `GET /load`, which returns a
per-region snapshot of the in-memory fleet simulator. Each region has:

- `capacity` — concurrent in-flight slots
- `active` — currently in-flight
- `utilization` = `active / capacity`
- `total_accepted` / `total_completed` / `total_failed` / `total_rejected`
- `p50_latency_ms` / `p95_latency_ms` (rolling window of 200 samples)
- `base_latency_ms` / `error_rate` (per-region "personality")

### Per-region personality

Hand-tuned in `_REGION_PERSONALITY`. Intentionally narrative — these
numbers are storytelling, not measurements.

| Region | Capacity | Base latency | Jitter | Error rate | Story                                               |
|--------|----------|--------------|--------|------------|-----------------------------------------------------|
| `DE`   | 14       | 60 ms        | 100 ms | 0.5%       | Big, fast, clean fleet. Default winner.             |
| `FR`   | 12       | 110 ms       | 140 ms | 0.3%       | Slow-but-clean nuclear; high reliability.           |
| `ES`   | 8        | 70 ms        | 120 ms | 2.0%       | Small, fast, more error-prone.                      |
| `DK1`  | 6        | 130 ms       | 180 ms | 1.0%       | Small island grid; slow, decent reliability.        |
| `RO`   | 6        | 100 ms       | 150 ms | 1.5%       | Small fleet, middling reliability.                  |

Other regions get the defaults: capacity 10, base 80 ms, jitter
120 ms, error rate 1%.

### Capacity overrides + saturation demo

Override capacity at process startup:

```bash
GREENSHIFT_CAPACITY=DE=5,FR=3 uvicorn api.main:app --reload --port 8000
```

Parsed by `_parse_capacity_overrides()` — format `code=N,code=N`,
invalid entries silently ignored. Latency / error rate are baked in
and not overridable.

`GREENSHIFT_CAPACITY=DE=2` plus running scenarios 1-4 in a tight loop
saturates DE quickly (each accepted slot is occupied 4-12 s,
dominated by the demo-cadence floor in `_sample_runtime_s`).
`_load_filter` in the optimizer drops saturated regions before
ranking, so subsequent jobs flow to FR / ES instead.

### Error injection

Per-region `error_rate` triggers `record_assignment().failed = True`
for a fraction of accepted slots. The orchestrator surfaces this in
the decision's explanation as `[fleet error simulated on <region>]`.
The slot is still occupied (errors are real-world failures, not
queue rejections); `total_failed` climbs in `/load`.

## In-memory cache and dashboard polling

`api/live.py` keeps a 60-second TTL on the `LiveSnapshot` returned by
`GET /live`. This is critical for dashboard performance:

```
First request:    cold (in-memory miss + SQLite cold) -> walks adapter pipeline,
                  may take 5-30s on first run after fresh init.
Within 60s:       in-memory hit -> sub-100ms.
After 60s:        in-memory miss + SQLite warm -> sub-1s usually
                  (just loads pre-cached HTTP responses).
After ~1 hour:    SQLite cold (carbon TTL expires) -> re-fetches a few
                  upstreams; still <10s.
```

If `/live` consistently takes >5 seconds, the in-memory cache is
cold and the SQLite cache is also empty. Run `python
scripts/prewarm_cache.py` to warm SQLite, then a single warm-up
`curl /live` to seed the in-memory cache. The in-memory cache is
per-process — multiple uvicorn workers each have their own.

`GET /live/{region}` shares the same cache as `GET /live`: the
per-region call falls through to the bundled snapshot and projects
out the matching row, so `/live/DE` then `/live` then `/live/FR`
re-uses one hydration pass.

## Cache hygiene

The `cache` table in `greenshift.db` accumulates rows over time.
Per-adapter TTLs (1h carbon, 1h prices, 15min GPU, 24h cloud bulk)
mean stale rows just expire on read; they don't break anything. But
the file does grow, and across a long demo session you might want to
reset.

Full reset:

```bash
rm greenshift.db
python scripts/init_db.py
python scripts/prewarm_cache.py
```

This re-applies the schema, re-seeds team budgets, and warms the
cache from scratch. It also clears the `decisions` log — so don't do
this mid-demo. Reset between demos, not during.

Partial reset (clear cache only, keep decisions and budgets):

```bash
sqlite3 greenshift.db 'DELETE FROM cache;'
python scripts/prewarm_cache.py
```

The schema is `CREATE TABLE IF NOT EXISTS` everywhere; the cache
table just gets repopulated by the next prewarm. No need to drop and
re-create.

## Monitoring during the demo

```bash
tail -f uvicorn.log
```

(or run uvicorn in a tmux pane / Streamlit terminal directly.)

The logger namespaces are:

- `greenshift.orchestrator` — per-job orchestration warnings
  (`adapter X failed: ...`).
- `greenshift.live` — `GET /live` adapter failures (rare; same
  exception path as the orchestrator).
- `greenshift.adapter.*` — per-adapter info / warning / error. The
  per-region 401s on free tiers log at INFO so the run isn't spammed.
  HTTP 5xx logs at WARNING.

For a single demo, watching the uvicorn stdout in its terminal is
enough. If you want to grep for which sources failed for which
regions during the demo:

```bash
grep "greenshift.adapter" uvicorn.log | grep -i "warn\|error"
```

Per-adapter warnings are expected — REE Spain 400s, OpenWeatherMap
free-tier 429s, Climate TRACE 404s. None of them block the demo.

## Postmortem: the decisions log

Every decision is written to the `decisions` table in
`greenshift.db` (schema in [`./internals.md`](./internals.md)). The
full `Decision` model is stored in the `payload` column as JSON, so
a postmortem can reconstruct every field that was returned to the
client — including `rejected_alternatives`, the LLM's `explanation`,
and `honest_savings_g`.

Read via the gateway:

```bash
curl 'http://localhost:8000/decisions?team=acme-research&since=2026-05-09T00:00:00Z&limit=200' | jq
```

Query parameters: `team` (optional, filter to one team), `since`
(ISO datetime; defaults to last 24h), `limit` (1-1000; default 50).

The dashboard's Trace tab queries this endpoint directly. Use it
for spot-checking after the demo:

```bash
# Was scenario 4 actually scheduled into a negative-price slot?
curl 'http://localhost:8000/decisions?limit=10' \
  | jq '.[] | select(.job_id == "scn4-neg-price")'
```

If `region` is `null` and `start_time` is `null`, that decision was a
budget refusal (see `orchestrator._refusal_decision`). The
`explanation` will say so; `budget_remaining_g` reflects the
projected remaining quota at the time of refusal.

The decisions table is **immutable** in the application code — the
write path uses `INSERT OR REPLACE` on `job_id`, but the
orchestrator never re-submits an existing `job_id` in normal flow.
Treat the table as append-only. For long-term retention, dump it as
JSONL with `sqlite3 greenshift.db "SELECT payload FROM decisions
ORDER BY decided_at" > decisions.jsonl`.

## See also

- [`./architecture.md`](./architecture.md), [`./setup.md`](./setup.md), [`../HOW_TO_USE.md`](../HOW_TO_USE.md), [`../README.md`](../README.md)
