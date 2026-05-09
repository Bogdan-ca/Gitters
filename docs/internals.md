# Internals

Internal modules the orchestrator depends on but that are neither an
adapter nor the optimizer. These pieces are invisible to the public API
contract — they own state, persistence, and side effects.

> Read first: [architecture.md](./architecture.md) for the request flow
> and where each of these modules sits, then [api.md](./api.md) for the
> HTTP surface that lets you observe them.

| Module | Owns | Persistence |
|---|---|---|
| [`api/budget.py`](#budget-guard-apibudgetpy) | Per-team carbon allocation, refusal policy | `budgets`, `budget_ledger` (SQLite) |
| [`api/decisions.py`](#decisions-log-apidecisionspy) | Append-only audit trail of every Decision | `decisions` (SQLite) |
| [`api/load.py`](#fleet-simulator-apiloadpy) | Per-region fleet simulator, latency / chaos | In-memory only |
| [`api/adapters/cache.py`](#ttl-cache-apiadapterscachepy) | TTL-keyed cache for every external HTTP call | `cache` (SQLite) |
| [`api/db/`](#sqlite-layer-apidb) | Schema, connections, migrations, region seed | `greenshift.db` |

---

## Budget guard (`api/budget.py`)

### Purpose

Per-team carbon allocation. The orchestrator asks whether a projected job
fits inside the team's monthly carbon budget; the service approves with
the post-check status, or refuses with a structured `BudgetRefusal`
exception. The guard does **not** debit on `check` — debiting happens in
a separate `record()` call once the orchestrator has committed.

### Tables touched

Defined in [`api/db/schema.sql`](../api/db/schema.sql):

- **`budgets`** — `team` PK, `allocated_g`, `period_start`, `period_end`.
  Holds the per-period allocation.
- **`budget_ledger`** — `id` PK, `team`, `job_id`, `consumed_g`, `at`.
  Indexed by `team`. Append-only — every committed decision lands one
  row, and the consumed total is `SUM(consumed_g) WHERE team = ?`.

The `period_*` columns are informational today; the optimizer doesn't
enforce them.

### Public API

```python
async def status(team: str) -> BudgetStatus | None
async def check(job: JobManifest, projected_g: float) -> BudgetStatus
async def record(team: str, job_id: str, consumed_g: float) -> None
```

- **`status(team)`** — returns the team's current `BudgetStatus` or `None`
  if the team is unknown. Used by `GET /budgets/{team}` and internally by
  `check`.
- **`check(job, projected_g)`** — three-state policy:
  - `< 85%` consumed → approve any priority.
  - `85% – 100%` → approve only if `job.priority == "high"`; otherwise raise.
  - `> 100%` → approve only if `job.priority == "high"`; otherwise raise.
  - Unknown team → raise immediately with a zeroed `BudgetStatus`.
- **`record(team, job_id, consumed_g)`** — append-only debit. One row per
  committed decision.

### `BudgetRefusal` and refusal-as-Decision

`check` raises `BudgetRefusal(message, status)` instead of returning an
error code. The orchestrator catches it and folds the refusal into a
**Decision with `region=None`** (see `_refusal_decision` in
[`api/orchestrator.py`](../api/orchestrator.py)) — every component
field is zeroed, `budget_remaining_g` reflects the refusal, and
`explanation` carries the refusal message.

This is deliberate: `POST /jobs` does **not** return HTTP 409 on refusal.
The endpoint returns 200 with a region-less Decision so consumers have
one shape to handle. The decision is still written to the audit log so
the "jobs that ran out of budget" story is queryable. Only `RuntimeError`
("no candidate slots") becomes a 503.

### `projected_overrun_pct`

Computed inside `status`:

```python
overrun_pct = max(0.0, ((consumed - allocated) / allocated) * 100.0) \
              if allocated else 0.0
```

It is the **already-consumed overrun** (clamped at 0 below allocation),
not a forward projection of `projected_g + consumed`. The forward-looking
ratio used by `check` (`projected_consumed / allocated`) is computed
inline and never persisted — only the post-check `BudgetStatus` is.

### Seeding budgets

Budgets are seeded by [`scripts/init_db.py`](../scripts/init_db.py):

```python
DEMO_BUDGETS = [
    ("acme-research", 5_000_000.0),
    ("acme-platform", 10_000_000.0),
]
```

Run `python scripts/init_db.py` from repo root once; it is idempotent
(`INSERT OR IGNORE`). To add a team, edit `DEMO_BUDGETS` and re-run, or
insert directly:

```sql
INSERT OR IGNORE INTO budgets (team, allocated_g, period_start, period_end)
VALUES ('your-team', 7500000.0, '2026-05-01', '2026-06-01');
```

The `period_*` columns are required by the schema. They are informational
today — not used by `check`.

---

## Decisions log (`api/decisions.py`)

### Purpose

Immutable append-only audit trail of every decision the orchestrator
emits. Includes refusals (region=null), successful placements, and every
intermediate mode. The dashboard's Trace tab and the
`scripts/run_benchmark.py` reporting both consume this table.

### Schema

`decisions` table from [`api/db/schema.sql`](../api/db/schema.sql):

| Column | Type | Notes |
|---|---|---|
| `job_id` | TEXT | Primary key. Re-submitting the same id REPLACES the prior row (`INSERT OR REPLACE`). |
| `team` | TEXT NOT NULL | |
| `decided_at` | TEXT NOT NULL | ISO datetime — when `write()` ran. |
| `region` | TEXT | Nullable: `NULL` on budget refusal. |
| `start_time` | TEXT | Nullable: `NULL` on refusal. |
| `total_carbon_g` | REAL | Duplicated from `payload` for query speed. |
| `naive_estimate_g` | REAL | Same. |
| `mode` | TEXT NOT NULL | `naive\|honest\|curtailment_only\|negative_price`. |
| `payload` | TEXT NOT NULL | Full `Decision` JSON for replay. |

Index: `idx_decisions_team_time ON decisions(team, decided_at)`.

### Public API

```python
async def write(decision: Decision, team: str, mode: str) -> None
async def list_recent(
    team: str | None = None,
    since: datetime | None = None,
    limit: int = 50,
) -> list[Decision]
```

- **`write`** — INSERT OR REPLACE on `(job_id)`. Stamps `decided_at = now()`.
- **`list_recent`** — read-side projection used by `GET /decisions`.
  Defaults: last 24 hours, no team filter, 50 rows. Always sorted
  `decided_at DESC`.

### Why payloads are stored as JSON

`Decision.model_dump_json()` is stored verbatim in the `payload` column so
`list_recent` can do a one-line replay:

```python
return [Decision.model_validate_json(row["payload"]) for row in rows]
```

That preserves the **full** Decision shape — `rejected_alternatives`,
`explanation`, every field on `CarbonComponents` — without us having to
keep schema columns in sync with the contract. Columns like
`total_carbon_g` and `region` are duplicated as scalars only so the index
can serve filter/sort queries efficiently.

### Indices

`idx_decisions_team_time` covers the only query the API serves:
`WHERE team = ? AND decided_at >= ? ORDER BY decided_at DESC LIMIT ?`.
The team-less variant scans on `decided_at` alone and is acceptable for
hackathon scale (low thousands of rows in a demo).

### Retention

There is none. `decisions` grows monotonically; nothing is purged.
Cleaning is the operator's responsibility — drop the rows directly with
`DELETE FROM decisions WHERE decided_at < ?` or wipe the whole DB by
deleting `greenshift.db`. The intent for the hackathon scope is "demo
runs are short, the file stays small."

---

## Fleet simulator (`api/load.py`)

### Purpose

In-memory model of a per-region pool of compute servers — capacity, latency
distribution, error injection. The orchestrator hands every accepted
decision to the fleet, which either holds the slot for a sampled service
time and reports success, or rejects (saturated) / errors (chaos). Drives
the demo dashboard's "load" tile and the `/load` endpoint.

State is process-local — `_TRACKER` is a module-level singleton that
holds a `dict[region_code, _RegionState]`. There is no persistence, so
restarting the API resets every counter.

### `_REGION_PERSONALITY` (the tuning table)

Every region has a hand-tuned tuple of (capacity, base latency, jitter,
error rate). Picked so the demo dashboard tells a story without manual
configuration:

```python
_REGION_PERSONALITY: dict[str, dict[str, float]] = {
    "DE":  {"capacity": 14, "base_latency_ms":  60, "jitter_ms": 100, "error_rate": 0.005},
    "FR":  {"capacity": 12, "base_latency_ms": 110, "jitter_ms": 140, "error_rate": 0.003},
    "ES":  {"capacity":  8, "base_latency_ms":  70, "jitter_ms": 120, "error_rate": 0.020},
    "DK1": {"capacity":  6, "base_latency_ms": 130, "jitter_ms": 180, "error_rate": 0.010},
    "RO":  {"capacity":  6, "base_latency_ms": 100, "jitter_ms": 150, "error_rate": 0.015},
}
```

Narrative each row encodes — DE is big, clean and fast (largest fleet,
lowest error rate; the "default safe choice"). FR is slow-but-steady
(110 ms base, 0.3% errors — long-haul nuclear analogy). ES is small and
error-prone (8 slots, 2% chaos — saturates in the demo and surfaces
rejections). DK1 is small and slow (Nordic "long way around"). RO is
small with mid-tier latency (the "edge of Europe" tile).

Any region not in `_REGION_PERSONALITY` falls back to the constants at the
top of the module: `_DEFAULT_CAPACITY=10`, `_DEFAULT_BASE_LATENCY_MS=80`,
`_DEFAULT_JITTER_MS=120`, `_DEFAULT_ERROR_RATE=0.01`. That covers GB,
NL, BE, AT, PT, IT-NORD, PL, SE3, FI, NO2, and every US BA.

### Public API

```python
async def configure(regions: Iterable[str]) -> None
async def record_assignment(region: str) -> AssignmentOutcome
async def snapshot() -> list[LoadSnapshot]
async def utilization_map(regions: Iterable[str]) -> dict[str, float]
```

- **`configure`** — idempotently registers regions. Lifespan handler in
  `api/main.py` calls this once with every region from the DB.
- **`record_assignment`** — the assignment hook. Called from
  `orchestrator.run` immediately after a decision is committed.
- **`snapshot`** — list-of-LoadSnapshot for the dashboard. Sorted alpha
  by region.
- **`utilization_map`** — `{region: utilization 0..1}`. Consumed by
  `optimizer.optimize` to spread load across regions and skip saturated
  ones. See [optimizer.md](./optimizer.md) for the load-aware ranking.

### `AssignmentOutcome`

```python
@dataclass
class AssignmentOutcome:
    accepted: bool
    rejected: bool = False  # saturation: region was full
    failed: bool = False    # chaos: server returned an error
    latency_ms: float = 0.0
    region: str = ""
```

Three independent axes:

| Field | Meaning |
|---|---|
| `accepted` | Slot was not saturated, capacity decremented. |
| `rejected` | All slots full. `accepted=False`, no slot held. |
| `failed`   | Slot held, but the eventual completion will report a chaos error. |

Note that `failed=True` and `accepted=True` co-occur: the slot is still
held, only the eventual completion is marked failed. The orchestrator
reflects each case in the Decision's `explanation` so the LB simulator
dashboard can render queue / overload pressure.

### Release pattern

`record_assignment` does not block the caller for the simulated service
time. Instead, it schedules the release via the asyncio loop:

```python
loop = asyncio.get_event_loop()
loop.call_later(
    runtime_s,
    lambda r=region, f=failed: asyncio.create_task(self._release(r, f)),
)
```

`_release` reacquires the lock, decrements `active`, and increments
`total_completed` (or `total_failed`). The success/error counts move at
service-time, not at acceptance — that's why a fresh chaos test sees
`active==1` even when `failed=True` at acceptance.

### Service-time sampling

`_sample_runtime_s(cfg)` builds a wall-clock occupancy from three
components: a baseline (`base_latency_ms / 1000`), a uniform jitter
(`0..jitter_ms / 1000`), and a 4–12 s simulation floor
(`_DEFAULT_RUNTIME_MIN_S/MAX_S`). A 5% chance multiplies the jitter by
3 — that's the fat-tail kick that makes p95 diverge from p50.

The 4–12 second floor is the demo-cadence visibility hack: real HTTP
latencies (sub-second) would make saturation impossible to see on the
dashboard. The actual latency component piggybacks on top so percentile
differences across regions still show through.

### Capacity overrides

`GREENSHIFT_CAPACITY` env var. Format `REGION=N,REGION=N`:

```bash
export GREENSHIFT_CAPACITY="DE=5,FR=3"
```

Parsed by `_parse_capacity_overrides()` once per `configure()` call.
Invalid pairs (no `=`, non-int) are silently dropped; minimum is `1`.
This is how the load-test scenarios in `scripts/scenarios.py` create
saturation pressure on demand.

### Percentile helper

`_percentile(samples, pct)` is a nearest-rank percentile over the rolling
sample window (capped at 200 entries per region — `_sample_capacity`).
Empty list returns `0.0`. Used for `p50_latency_ms` and `p95_latency_ms`
in `LoadSnapshot`.

### `LoadSnapshot.as_dict` and `/load`

`LoadSnapshot.as_dict()` rounds floats to 1 / 3 decimal places so the
`/load` JSON payload is human-readable in browser dev tools.
`api/main.py` wraps the list with totals: `regions`, `total_active`,
`total_capacity`, `fleet_utilization`. The dashboard's load tile and
`scripts/load_balancer.py` poll this endpoint; see [api.md](./api.md)
for the full response shape.

---

## TTL cache (`api/adapters/cache.py`)

### Purpose

Every external HTTP call goes through this cache. It is the only thing
between adapter `_fetch` functions and `httpx.AsyncClient`. The
prewarm script and the live request path share the cache via SQLite,
so prewarming on demo morning means the live demo never makes a real
network call.

### Public API

```python
async def get(key: str, ttl_seconds: float) -> Any | None
async def set(key: str, value: Any) -> None
async def cached_fetch(
    key: str,
    ttl_seconds: float,
    fetcher: Callable[[], Awaitable[Any]],
) -> Any
```

`cached_fetch` is the only function adapters call:

```python
return await cache.cached_fetch(
    f"energinet:co2:{price_area}:{kind}",
    1800,
    lambda: _fetch(price_area, kind),
)
```

`get` / `set` are exposed for the rare adapter that wants finer-grained
control (e.g. read-then-conditionally-write).

### Why SQLite (not Redis or in-process)

Single-file durability, zero ops. Prewarm writes from one process
(`scripts/prewarm_cache.py`), live serves reads from another
(`uvicorn`); SQLite handles cross-process visibility for free.
In-process LRU was rejected because of the prewarm/serve split. Redis
was rejected because nothing else in the stack needs it.

### TTL semantics

TTL is **checked at read time**, not eviction time:

```python
if (time.time() - row["stored_at"]) > ttl_seconds:
    return None
```

A stale row stays in the table until it is overwritten by a fresh
`cached_fetch`. There is no background sweeper. If you want different
TTLs per call site, pass different `ttl_seconds` — the row is the same
key/value, but reads will use the calling adapter's TTL.

### Eviction policy

None. The `cache` table grows until you delete `greenshift.db`. For the
hackathon's data volume (a few hundred adapter calls × 30-min TTLs),
the file stays under 1 MB. If you need to wipe:

```bash
rm greenshift.db
python scripts/init_db.py
```

(or just `DELETE FROM cache;`).

---

## SQLite layer (`api/db/`)

### `schema.sql`

Five tables, one file:

| Table | Purpose |
|---|---|
| `cache` | TTL key/value cache — see [TTL cache](#ttl-cache-apiadapterscachepy) |
| `budgets` | Per-team allocation — see [Budget guard](#budget-guard-apibudgetpy) |
| `budget_ledger` | Running consumption — see [Budget guard](#budget-guard-apibudgetpy) |
| `decisions` | Immutable audit trail — see [Decisions log](#decisions-log-apidecisionspy) |
| `regions` | Static reference: code, EmapsZone, EIC, lat/lng, AWS/Azure region |

The `regions` seed runs as `INSERT OR IGNORE` so re-running `init_db()`
is idempotent. There are 20 seeded rows: 15 European zones + 5 US BAs.

### `connection.py`

```python
@asynccontextmanager
async def connect():
    """Yield an aiosqlite connection with row factory set to dicts."""

async def init_db() -> None:
    """Apply schema.sql. Idempotent — uses CREATE TABLE IF NOT EXISTS."""
```

`DB_PATH` is read from the `GREENSHIFT_DB` env var, defaulting to
`greenshift.db` in the cwd. Every consumer (orchestrator, budget,
decisions, cache) goes through `connect()`.

### `_migrate_regions_cloud_columns`

The schema-evolution pattern, kept narrow on purpose. Old DBs predate
the `aws_region` / `azure_region` columns; we'd rather not drop them.
Before `executescript(schema)` runs, this function checks `PRAGMA
table_info(regions)`:

```python
cur = await conn.execute("PRAGMA table_info(regions)")
rows = await cur.fetchall()
if not rows:
    return  # fresh DB; schema.sql will create the table with all columns
cols = {row["name"] for row in rows}
if "aws_region" not in cols:
    await conn.execute("ALTER TABLE regions ADD COLUMN aws_region TEXT")
if "azure_region" not in cols:
    await conn.execute("ALTER TABLE regions ADD COLUMN azure_region TEXT")
```

`init_db` calls it **before** running `executescript(schema)` because
the seed `INSERT OR IGNORE` references the new columns by name; without
the migration, a stale schema's INSERT would fail with "no such column".

`_backfill_regions_cloud_columns` fills the new columns for the original
6 zones (DE, DK1, ES, RO, FR, GB) using `COALESCE`, so it never overwrites
operator-set values.

### Region seed

`schema.sql` ships the canonical seed (the `INSERT OR IGNORE` block at
the bottom of the file). [`regions.json`](../regions.json) carries the
same data in a richer form (the `eia_respondent` field for US zones is
JSON-only). The two sources are kept in lockstep manually; if you add a
zone, update both. See [development.md → Adding a new region](./development.md#adding-a-new-region).

### Why aiosqlite

Every consumer of `connect()` is async — orchestrator, adapters, the
cache wrapper, the FastAPI handlers. Using stdlib `sqlite3` would force
every call site to either `asyncio.to_thread` or block the event loop.
`aiosqlite` keeps the contract uniform: `async with connect() as conn:
await conn.execute(...)` everywhere. Performance is more than adequate
at hackathon scale.

---

## Cross-references

- HTTP endpoints that surface this state: [api.md](./api.md).
- Architecture overview placing these in the request flow:
  [architecture.md](./architecture.md).
- Adding new adapters / regions / endpoints: [development.md](./development.md).
- Test patterns covering each module: [testing.md](./testing.md).
