# GreenShift architecture

This is the engineer-facing overview. It describes how the pieces fit
together, what the contracts are, and which invariants the codebase
relies on. For end-user instructions see [`../HOW_TO_USE.md`](../HOW_TO_USE.md);
for setup mechanics see [`./setup.md`](./setup.md); for demo / runbook
material see [`./operations.md`](./operations.md).

## High-level diagram

Three OS processes share a single SQLite file. Nothing else crosses
process boundaries; there is no message bus, no queue, no service mesh.

```
                                      .env (python-dotenv on import)
                                                |
                                                v
   HTTP client                         +------------------+
   (curl, dashboard, scenarios.py) --> | FastAPI gateway  |  api/main.py
                                        +------------------+
                                                |
                  +-----------------------------+----------------------------+
                  |                             |                            |
                  v                             v                            v
         orchestrator.run()             live.snapshot()            load.snapshot() / record_assignment()
         (POST /jobs)                   (GET /live, /live/{r})     (GET /load)
         simulator.tick()               sustainability.snapshot()  insights.snapshot()
         (in-process traffic gen)       (GET /sustainability)      (GET /simulation/insights)
         sandbox.build_world()          agent_planner.plan()
         (POST /agent/plan)             (LLM-as-planner sandbox)
                  |                             |                            ^
                  v                             v                            |
         build (region x hour)          build 1 slot per region              |
         CandidateSlot grid             for the current floor-hour           |
         (capped at 240 slots)                  |                            |
                  |                             |                            |
                  +--------------+--------------+                            |
                                 |                                           |
                                 v                                           |
              +---------------------------------------------+                |
              | adapter pipeline (api/adapters/__init__.py) |                |
              |  carbon -> price -> mix -> US -> static     |                |
              |  -> cloud -> GPU -> weather                 |                |
              |  every adapter mutates slots in place;      |                |
              |  silent-skips on missing creds / HTTP errors|                |
              +---------------------------------------------+                |
                                 |                                           |
                                 v                                           |
                    +-------------------------+                              |
                    | optimizer.optimize()    |  pure function, no I/O      |
                    | modes: naive | honest   |                              |
                    |        | curtailment    |                              |
                    |        | negative_price |                              |
                    +-------------------------+                              |
                                 |                                           |
                  +--------------+----------------+                          |
                  v                               v                          |
          budget.check / record           agent.explain                      |
          (BudgetRefusal -> Decision      (Gemini -> Groq -> ... ->         |
           with region=None)               templated, zero authority)        |
                  |                               |                          |
                  +-------------+-----------------+                          |
                                |                                            |
                                v                                            |
                      decisions.write (immutable log)                        |
                                |                                            |
                                v                                            |
                          load.record_assignment ---------------------------+
                                |
                                v
                            Decision JSON
                                |
                                v
                            HTTP response

       +----------------------+        +----------------------+
       | Streamlit dashboard  |  GETs  | scripts/prewarm_cache|  one-shot
       | dashboard/app.py     | -----> | (separate process,    |  exercises every
       | (separate process)   |        |  populates SQLite     |  adapter against
       +----------------------+        |  cache before demos)  |  a 5-region x 48h
                  ^                    +----------------------+  grid
                  | polls /live, /load, /decisions
                  |
       +----------------------+
       |  greenshift.db       |  single SQLite file:
       |   - cache (TTL kv)   |    cache, budgets, budget_ledger,
       |   - budgets          |    decisions, regions
       |   - budget_ledger    |
       |   - decisions        |
       |   - regions          |
       +----------------------+
```

## The frozen-contracts principle

`api/contracts.py` is frozen at hour 1 of the build. Once the team
agreed on the Pydantic / dataclass shapes, no other module is allowed
to change them. This is what makes the parallel build plan in
[`../architecture-plan.md`](../architecture-plan.md) work: six sub-agents
own disjoint adapter files, each writes into a slice of `CandidateSlot`,
and none of them ever needs to touch each other's code.

The frozen models are:

- `JobManifest` — what comes in over `POST /jobs`.
- `CandidateSlot` — the unified shape every adapter writes into.
- `CandidateResult` — what the optimizer hands back.
- `Decision` — what goes out over the HTTP boundary and into the log.
- `BudgetStatus` — projection from the budget ledger.
- `LiveRegionState` / `LiveSnapshot` — what `GET /live` returns.

Nothing else crosses module boundaries. Adapters never call each other.
The orchestrator never imports an adapter directly — it walks
`all_adapters()` from `api/adapters/__init__.py`. The optimizer is a
pure function over `list[CandidateSlot]`; it has no I/O, no logger
calls, no awareness that adapters exist. The agent receives a
`CandidateResult` plus the trace and produces a string; it cannot
write to the slot or the decision.

## The adapter protocol

`api/adapters/base.py`:

```python
class Adapter(Protocol):
    name: str
    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        ...
```

Three contracts an adapter MUST honor:

1. **Mutate in place.** Adapters write into the slot dataclass fields
   directly. `hydrate` returns the same list it was given. The optimizer
   gets one unified shape regardless of how many sources contributed.
2. **Silent-skip on failure.** If a key is unset, an HTTP call 401s, an
   SDK isn't installed, the adapter logs at INFO/WARNING and leaves its
   fields at their default value. `hydrate` MUST NOT raise out of the
   adapter — the orchestrator's `try/except` is a defense-in-depth
   second layer, not the primary failure handler.
3. **Own a disjoint slice of `CandidateSlot`.** Each adapter writes
   only the fields documented in its docstring. When two adapters can
   in principle write the same field (e.g. ElectricityMaps and
   Energinet both populate `intensity_g_per_kwh` for DK1), the second
   adapter in the pipeline is the one that wins — see hydration
   order below.

Adapters never call each other. They never read each other's outputs
except via the slot dataclass. There is no shared state between
adapters beyond the SQLite cache (`api/adapters/cache.py`) and the
slot list itself.

## Hydration order

Defined exclusively in `api/adapters/__init__.py::all_adapters()`. The
orchestrator and the prewarm script and `live.snapshot()` all walk
the same list.

```
1. Carbon intensity
   ElectricityMaps           -> non-GB EU zones (free tier locks to one)
   UK Carbon Intensity (NESO) -> GB only
   Energinet                  -> DK1 only

2. Wholesale prices
   EnergyCharts              -> no-auth EU prices
   ENTSOE Prices             -> override when ENTSOE_TOKEN is set
   Elexon BMRS               -> GB settled-only

3. Generation mix
   ENTSOE Generation          -> EU zones with ENTSOE_TOKEN
   SMARD                      -> DE TSO subregions
   REE Spain                  -> ES (flaky API)
   RTE eCO2mix                -> FR (no forecast — settled only)

4. US grid
   EIA                        -> all 5 US BAs when EIA_API_KEY set
   CAISO                      -> US-CAL no-auth backstop
   Statnett                   -> NO2 hydro-floor backstop

5. Static context
   Climate TRACE              -> regional inventory for the agent narrative

6. Cloud pricing
   AWS Spot (boto3)
   AWS Pricing Bulk (anonymous CDN; only fills when boto3 didn't)
   Azure Retail
   GCP Pricing
   Hetzner

7. GPU pricing
   Vast.ai -> RunPod -> Lambda Labs (cheapest wins via in-place compare)

8. Weather
   Open-Meteo                  -> primary
   Visual Crossing / OpenWeatherMap / Tomorrow.io  -> fill missing fields
   NASA POWER                  -> climatological tail-fallback
```

### Why this order

**Government / TSO sources run AFTER their commercial counterparts, not
before.** This is intentional. ElectricityMaps is the easy primary, but
its free tier locks to a single zone and falls back to a 350 g/kWh
constant for everything else. By running NESO, Energinet, RTE, etc.
*after* ElectricityMaps, the gov source's authoritative number
overwrites the conservative constant for the zones it covers. The
pipeline ends up with: ElectricityMaps for the one paid zone, real gov
data for GB / DK1 / FR / NO2, fallback constant for the rest. Without
this ordering you would lose the gov data whenever ElectricityMaps
returned anything at all.

The same logic applies to ENTSO-E vs. national TSOs (SMARD, REE, RTE):
ENTSO-E is gated by helpdesk approval and often only partially covers
generation mix. The national TSOs run after it so that when a
real-time number is available it overwrites whatever ENTSO-E managed
to publish.

**Weather backups run last.** Open-Meteo is reliable, no-auth, and
covers every coordinate in `regions.json`. Visual Crossing /
OpenWeatherMap / Tomorrow.io are smaller free tiers and only need to
fill in fields the primary missed (different APIs gate solar
irradiance behind different paywalls). NASA POWER is the
climatological median — useful when every live source has missed,
worth nothing when one has succeeded. Running it last preserves that
hierarchy.

**The LLM agent runs AFTER optimization, not as part of it.** This is
the most important invariant in the codebase. `agent.explain()` takes
the already-chosen `CandidateResult` and the trace as inputs and
produces a string. It cannot mutate the decision, cannot vote on which
slot to pick, cannot reorder the trace. The LLM has zero scheduling
authority. If every LLM provider in the chain is down,
`agent.explain()` returns the deterministic templated explanation;
the decision stands.

## Failure semantics

GreenShift is designed to keep returning decisions when upstream data
sources fail. The chain of guarantees:

1. **Adapters silent-skip.** Missing creds, 401s, 404s, timeouts,
   HTTP 500s, malformed JSON — all logged at WARNING / INFO; the
   adapter returns the slot list unchanged. Default field values
   (`0.0`, `None`, `""`) signal "unavailable" to downstream code.
2. **The orchestrator wraps every `hydrate` call** in a `try/except`
   as defense-in-depth (see `orchestrator._build_candidates`).
   A bug that lets an exception escape an adapter is logged but does
   not abort the request.
3. **The optimizer treats default field values as "signal unavailable"**
   rather than "value is zero". For example, `marginal_intensity()`
   only swaps to the gas-on-margin proxy when `fossil_pct > 20`, so a
   slot with `fossil_pct=0.0` (the default) is left at its
   `intensity_g_per_kwh` rather than being misclassified as 100%
   renewable. The negative-price branch only fires when the price
   adapter actually flagged it.
4. **The system never refuses a job because of upstream flakiness.**
   The only refusal path is the budget guard (`api/budget.py`). When
   it raises `BudgetRefusal`, the orchestrator catches it and produces
   a structured `Decision` with `region=None`, `start_time=None`, and
   the refusal message in `explanation`. The HTTP response is 200, not
   409 — the refusal is a Decision, not an error. (`POST /jobs` does
   raise 503 if zero candidate slots could be built — that means the
   request itself is unsatisfiable, not that anything is broken.)

The only place a 5xx escapes is `RuntimeError("no candidate slots
could be hydrated")`, which only fires when the candidate grid itself
came back empty (caller's `allowed_regions` matches no rows in
`regions`).

## Optimizer modes

The optimizer is `api/optimizer.py`. Pure function, no I/O. Same
inputs always produce the same output. There are four modes; the
`JobManifest.mode` literal selects between them.

| Mode               | Filter                                             | Score      | What it shows                                                                 |
|--------------------|----------------------------------------------------|------------|-------------------------------------------------------------------------------|
| `naive`            | none                                               | `naive_g`  | Strawman baseline. Grid average x kWh, no marginal correction, no transfer.   |
| `honest`           | none                                               | `total_g`  | Default. Marginal estimator + transfer + cold-start; soft renewable discount. |
| `curtailment_only` | `curtailment_mwh > 0` OR (low fossil AND wind+solar > 0) | `total_g`  | Forces a renewable-rich slot.                                                 |
| `negative_price`   | `is_negative_price`                                | `total_g`  | The pitch. Slots where wholesale clears < 0; treats execution carbon as zero. |

Falls back to the unfiltered minimum if no slot passes the hard
filter, so the optimizer never returns `None`. Callers can detect
"filter found nothing" by checking
`best.negative_price_active == (mode == "negative_price")`.

A soft load-spreading bias (`LOAD_PENALTY_MAX = 0.40`) is applied to
the *ranking score only* — `result.total_g` is never altered, so
reported carbon is always the deterministic optimizer output. Regions
that are fully saturated (`utilization >= 1.0`) are dropped by
`_load_filter` before ranking.

For the full mode-by-mode walk-through see [`./optimizer.md`](./optimizer.md).

## The LLM provider chain

`api/agent.py` is a single multi-provider module. First provider with
a key set wins; on transient error or malformed JSON, fall through.

| # | Provider | Env vars                                            |
|---|----------|-----------------------------------------------------|
| 1 | Gemini   | `GEMINI_API_KEY`                                    |
| 2 | Groq     | `GROQ_API_KEY`                                      |
| 3 | Cerebras | `CEREBRAS_API_KEY`                                  |
| 4 | Mistral  | `MISTRAL_API_KEY`                                   |
| 5 | OpenRouter | `OPENROUTER_API_KEY`                              |
| 6 | Cloudflare | `CLOUDFLARE_AI_TOKEN` + `CLOUDFLARE_ACCOUNT_ID`   |
| 7 | Cohere   | `COHERE_API_KEY`                                    |
| 8 | OpenAI   | `OPENAI_API_KEY`                                    |
| 9 | Templated fallback | (none — always available)                 |

The chain is documented in detail in [`./agent.md`](./agent.md). The
critical invariant from this doc's perspective is that the LLM has
zero scheduling authority — it consumes a `CandidateResult` and
produces a string, nothing else.

## Cache architecture

Two layers, intentionally distinct:

1. **Per-adapter SQLite TTL cache** (`api/adapters/cache.py`). Every
   external HTTP call is wrapped through `cached_fetch(key, ttl,
   fetcher)`. The cache lives in `greenshift.db` in the `cache` table
   (key, value, stored_at). Adapters pick their own TTLs:
   - Carbon intensity: ~1 hour
   - Day-ahead prices: ~1 hour
   - GPU spot pricing: ~15 minutes
   - Cloud bulk pricing: ~24 hours
   - Climate TRACE static inventory: 24+ hours

   Re-running `scripts/prewarm_cache.py` is idempotent and free;
   second runs read entirely from cache.

2. **In-memory 60-second cache in `api/live.py`.** Wraps the
   `GET /live` hydration. Multiple dashboard polls within a 60-second
   window get the same `LiveSnapshot` object without re-walking the
   adapter pipeline. Per-process; not shared between FastAPI workers,
   but uvicorn `--reload` runs single-process by default.

   The two layers compose: in-memory absorbs burst polling
   (dashboard refreshes every few seconds), SQLite absorbs slower
   polling and the prewarm-script writes. The cold path (in-memory
   miss + SQLite miss) walks the adapter pipeline; the warm path
   (in-memory hit) is sub-100ms.

## Process boundaries

Three OS processes:

1. **FastAPI gateway** — `uvicorn api.main:app --reload --port 8000`.
   Handles `POST /jobs`, `GET /live`, `GET /live/{region}`,
   `GET /load`, `GET /budgets/{team}`, `GET /decisions`,
   `GET /sustainability`, `GET /sustainability/{region}`,
   `/simulation/*` (`state` / `start` / `stop` / `pairs` / `insights`),
   `POST /agent/plan`, and `GET /healthz`. Holds the in-memory `live` and
   `sustainability` caches and the `_LoadTracker` state for the
   simulated server fleet, plus the in-process `simulator` background
   task that fires the baseline-vs-GreenShift twin jobs.

2. **Streamlit dashboard** — `streamlit run dashboard/app.py
   --server.port 8501`. Polls the gateway over HTTP. Has its own
   process state but no business logic; renders only.

3. **Prewarm script** — `python scripts/prewarm_cache.py`. One-shot.
   Builds a 20-region x 48-hour candidate grid, runs every adapter
   against it, prints per-adapter coverage. Writes only to the SQLite
   cache; doesn't touch decisions or budgets.

   Demo scenarios script (`python scripts/scenarios.py`) is a fourth
   process when invoked, but it's just an HTTP client to the gateway.

**SQLite is the only shared state.** No socket, no IPC, no message
bus. The dashboard reads `decisions` for the trace tab; the gateway
writes `decisions` and `budget_ledger`; the prewarm script writes
`cache`. Concurrent readers are fine; concurrent writers will hit the
SQLite single-writer constraint and one will retry. In practice the
prewarm script and the gateway never write at the same time during a
demo (prewarm runs ~30 min before).

For schema details see [`./internals.md`](./internals.md).

## The simulator and the agent-planner sandbox

Two pieces of code sit alongside the optimizer to make the demo
auditable:

- **`api/simulator.py`** — in-process traffic generator. Each tick
  synthesizes a `JobManifest`, runs `orchestrator.run` with
  `mode="baseline"` (carbon-blind LB strawman) and again with
  `mode="honest"` (GreenShift). The two decisions share a base job-id
  with `…-base` and `…-gs` suffixes so the dashboard can pair them.
  Auto-starts at backend boot unless `GREENSHIFT_AUTO_SIMULATE=0`.
  `api/insights.py` aggregates the pairs and runs the LLM provider
  chain to produce a 1-sentence headline + 3 bullet observations; the
  prompt requires at least one bullet to address the
  `savings_to_overhead_ratio` so the narration can't gloss over
  GreenShift's pipeline cost.

- **`api/sandbox.py` + `api/agent_planner.py`** — read-only world for
  `POST /agent/plan`. Hands the LLM a batch of jobs plus four tools
  (`list_zones`, `forecast`, `what_would_optimizer_do`, `score_plan`).
  The agent's proposed assignments are then re-scored with the same
  `optimizer.score_slot` function the production path uses, so the
  agent-vs-optimizer comparison is honest. Nothing in this path
  writes to the decisions log, the budget ledger, or the load fleet.
  Disqualification rules in `api/main.py::agent_plan` ensure an agent
  can't "win" by intentionally producing 0-g malformed entries.

Both lanes feed off the same hydrated candidate pool; the only thing
that varies is which slot the policy picks.

## Where to read next

- Adapter-by-adapter docs: [`./adapters.md`](./adapters.md)
- Optimizer math, mode mechanics, filter semantics: [`./optimizer.md`](./optimizer.md)
- LLM provider chain mechanics + prompt template: [`./agent.md`](./agent.md)
- DB schema, migration paths, table-by-table: [`./internals.md`](./internals.md)
- Setup mechanics for engineers: [`./setup.md`](./setup.md)
- Demo runbook + cache hygiene: [`./operations.md`](./operations.md)
- End-user how-to (which API does what): [`../HOW_TO_USE.md`](../HOW_TO_USE.md)
- Original architecture plan / parallel build doc: [`../architecture-plan.md`](../architecture-plan.md)
