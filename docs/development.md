# Development

How to extend GreenShift without breaking the existing pipeline. Read
[architecture.md](./architecture.md) first if you don't yet have the
mental model of "every adapter is a `hydrate(slots)` mutator with no
opinion about other adapters."

---

## Adding a new data adapter

A clean reference is [`api/adapters/energinet.py`](../api/adapters/energinet.py):
no auth, two endpoints (forecast + actual), region-scoped to DK1, full
silent-skip on every failure mode. Read it before writing your own.

### Recipe

1. **Create the module.** New file at `api/adapters/<name>.py` with the
   standard imports:

   ```python
   from __future__ import annotations

   import logging
   from typing import Any

   import httpx

   from api.adapters import cache
   from api.adapters.base import regions
   from api.contracts import CandidateSlot

   log = logging.getLogger("greenshift.adapter.<name>")
   ```

2. **Define an adapter class** with a `name: str` attribute and an
   `async hydrate(self, slots) -> list[CandidateSlot]` method. The
   `Adapter` Protocol (see [`api/adapters/base.py`](../api/adapters/base.py))
   is structural, not abstract — you don't subclass anything.

3. **Wrap every external call with the cache.** `cache.cached_fetch(key,
   ttl, fetcher)` is the only function adapters should call to talk to
   the network. Pick a TTL appropriate to the data freshness (carbon /
   prices ~30 min, GPU pricing ~1 h, climate inventories ~24 h). Key
   namespaces: prefix with the adapter name, then dimensions:
   `energinet:co2:DK1:forecast`, `vast_ai:offers:DE:RTX_4090`, etc.

4. **Catch every exception per region; log a warning; never raise.**
   The orchestrator's `_build_candidates` loop already wraps adapters in
   a try/except, but that's belt-and-braces. Your `hydrate` method
   contractually never raises. A dead upstream means defaults flow
   through, not a 500.

5. **Mutate slot fields in place.** Pre-existing-value semantics: read
   the existing field, only overwrite when the existing value is the
   default (`None`, `0.0`, `""`). This is what lets the priority chain
   work — ElectricityMaps writes first, government sources override
   only their region; Open-Meteo writes weather first, commercial APIs
   fill in only the fields the primary missed.

   Example pattern from [`api/adapters/openweathermap.py`](../api/adapters/openweathermap.py):

   ```python
   if slot.wind_speed_ms is None:
       slot.wind_speed_ms = bucket_wind
   if slot.cloud_cover_pct is None:
       slot.cloud_cover_pct = bucket_cloud
   ```

6. **Register the adapter in [`api/adapters/__init__.py::all_adapters()`](../api/adapters/__init__.py).**
   Slot it into the right priority group:

   ```
   carbon → price → mix → cloud → GPU → weather
   ```

   Within each group, government / official sources run *after*
   commercial counterparts so they override the free-tier fallback. See
   the docstring at the top of `__init__.py` for the rationale and the
   exact ordering rules.

7. **Update [`scripts/prewarm_cache.py::_populated()`](../scripts/prewarm_cache.py)**
   so the prewarm summary reports how many slots got real data from
   your adapter. Pick the field your adapter mutates as the success
   signal:

   ```python
   if adapter_name == "yournew":
       return sum(1 for s in slots if s.intensity_source == "yournew")
   ```

8. **Document the env var in [`.env.example`](../.env.example).** Even
   if your adapter has no auth, add a one-line comment in the relevant
   section so the operator knows it exists. Keep the env-var naming
   consistent: `<UPPERSNAKE>_API_KEY` or `<UPPERSNAKE>_TOKEN`.

9. **Write tests** in the appropriate `tests/test_adapters_*.py` file.
   Patch `httpx.AsyncClient` at the **adapter module path** — not at
   `httpx` itself — so other adapters running in the same test process
   are unaffected. See [testing.md](./testing.md) for the
   `_MockAsyncClient` pattern and the `_bypass_cache` autouse fixture.

10. **(Optional)** Add a row to [`HOW_TO_USE.md`](../HOW_TO_USE.md) with
    a curl smoke test: "with VAST_AI_API_KEY set, `curl /live/DE | jq
    '.gpu_provider'` should print `vast_ai`".

### Skeleton

```python
"""<Adapter name> adapter.

API:        https://example.com/api
Owner:      <Org>
Auth:       <None | API key | OAuth>
Fields populated:
    - ``<field>``     -- description
Failure mode: silent skip per-region.
"""
from __future__ import annotations

import logging
from typing import Any

import httpx

from api.adapters import cache
from api.adapters.base import regions
from api.contracts import CandidateSlot

log = logging.getLogger("greenshift.adapter.example")

EXAMPLE_BASE = "https://api.example.com/v1"
_TTL = 1800

# Region code -> the upstream's region identifier.
_REGION_MAP: dict[str, str] = {
    "DE": "de-central",
    "FR": "fr-paris",
}


async def _fetch(upstream_region: str) -> dict[str, Any]:
    """Hit the upstream once, return the parsed JSON."""
    url = f"{EXAMPLE_BASE}/data"
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.get(url, params={"region": upstream_region})
    r.raise_for_status()
    return r.json()


async def _get(upstream_region: str) -> dict[str, Any]:
    return await cache.cached_fetch(
        f"example:data:{upstream_region}", _TTL,
        lambda: _fetch(upstream_region),
    )


class ExampleAdapter:
    name = "example"

    def __init__(self, regions_map: dict[str, dict] | None = None) -> None:
        self.regions = regions_map or regions()

    async def hydrate(self, slots: list[CandidateSlot]) -> list[CandidateSlot]:
        regions_needed = {s.region for s in slots if s.region in _REGION_MAP}
        data: dict[str, dict[str, Any]] = {}
        for region in regions_needed:
            try:
                data[region] = await _get(_REGION_MAP[region])
            except Exception as exc:
                log.warning("example fetch failed for %s: %s", region, exc)
                data[region] = {}

        for s in slots:
            payload = data.get(s.region) or {}
            value = payload.get("value")
            if value is None:
                continue
            # Only overwrite default values — preserve upstream priority.
            if s.intensity_g_per_kwh == 0.0:
                s.intensity_g_per_kwh = float(value)
                s.intensity_source = "example"
        return slots
```

---

## Adding a new region

1. **Add a row to [`regions.json`](../regions.json)** with the required
   keys. Required for every region: `emaps`, `entsoe_eic` (use `""` if
   not in ENTSO-E), `lat`, `lng`, `aws_region`, `azure_region`,
   `display_name`. Required for US regions: `eia_respondent` (the EIA
   v2 BA code, e.g. `CISO` for California). Use the existing rows as
   reference for column ordering.

2. **Update [`api/db/schema.sql`](../api/db/schema.sql)'s seed
   `INSERT OR IGNORE`.** Add a row matching `regions.json` exactly. The
   schema enforces non-null lat/lng/EIC; pass `''` for EIC if the
   region is not on ENTSO-E.

   For an existing dev database, the migration logic in
   `_migrate_regions_cloud_columns` only handles **column** evolution,
   not **row** evolution. To add a region to a live DB without
   reinitialising:

   ```sql
   INSERT OR IGNORE INTO regions (code, emaps_zone, entsoe_eic, ...) VALUES (...);
   ```

3. **Update `api/db/connection.py::_backfill_regions_cloud_columns`**
   if you want backward compat with old DBs whose `regions` row pre-dates
   AWS/Azure mappings. New regions usually don't need this — they're
   inserted with the new columns set from the start. Touch this only if
   you ship a *new* row that an *old* operator might already have.

4. **Verify adapter coverage.** Most adapters auto-pick-up new regions
   via the `regions()` helper:

   - **Auto-pickup (does the right thing):** ElectricityMaps, Open-Meteo,
     Visual Crossing, OpenWeatherMap, Tomorrow.io, NASA POWER, Climate
     TRACE, AWS Spot, AWS Pricing Bulk, Azure Retail, Hetzner.
   - **Region-pinned (won't help unless you also add it):** UK Carbon
     Intensity (GB only), Energinet (DK1 only), RTE (FR only), REE
     (ES only), SMARD (DE only), Elexon BMRS (GB only), Statnett (NO2
     only), CAISO (US-CAL only), EIA (any US BA in `regions.json` with
     `eia_respondent`), Energy-Charts (its hardcoded BZN mapping; check
     the source).

   For the catalogue with field-by-field coverage, see the original
   adapter docstrings (`api/adapters/<name>.py` top-of-module).

---

## Adding a new LLM provider

The chain lives in [`api/agent.py`](../api/agent.py). New providers
slot in identically to existing ones — pick the closest existing
implementation as a template (Gemini for native SDK, Groq for
OpenAI-compatible HTTP, Cloudflare for raw `httpx` POST).

1. **Implement `_try_<name>(user_payload) -> dict | None`** in
   `api/agent.py`. The function must return either a parsed dict the
   `_validate_response` helper can accept, or `None` on any failure
   (including missing env vars).

2. **Lazy-import the SDK inside the function** so a missing package
   doesn't break the rest of the agent on import:

   ```python
   try:
       import some_provider_sdk  # type: ignore
   except ImportError:
       log.info("some_provider SDK not installed; skipping")
       return None
   ```

3. **Catch every exception internally; return `None`.** Never raise
   from `_try_*`. The agent's outer loop has a guard, but failing inside
   the function keeps log noise focused.

4. **Append `(NAME, _try_<name>)` to `_PROVIDERS`.** Order matters —
   the chain stops at the first non-None return. Position by latency,
   cost, or reliability tradeoff.

5. **Document env vars in [`.env.example`](../.env.example) and
   `docs/agent.md`** (when that doc lands; until then, the docstring at
   the top of `api/agent.py` is the source of truth).

6. **Add a test in [`tests/test_agent_fallback.py`](../tests/test_agent_fallback.py).**
   Add the env var to `_PROVIDER_ENV_VARS` and the function name to
   `_TRY_FUNCS`. Then write a fall-through test that patches your new
   provider as the winner. See [testing.md](./testing.md) for the
   `_PROVIDERS` snapshot-at-import-time gotcha — you must rebuild
   `_PROVIDERS` after monkeypatching.

---

## Adding a new optimizer mode

1. **Pick a mode name.** Add it to the `Literal[...]` slot on
   `JobManifest.mode` in [`api/contracts.py`](../api/contracts.py).
   Existing modes: `naive | honest | curtailment_only | negative_price`.

2. **Update `_filter_passes` and the branch logic in `optimize()`** in
   [`api/optimizer.py`](../api/optimizer.py). Pure functions only, no
   I/O. The mode either:
   - Filters the candidate set (like `negative_price` returns only
     slots where `is_negative_price`), or
   - Changes the cost function (like `naive` minimises `naive_g`
     instead of `total_g`), or both.

3. **Add tests** in [`tests/test_optimizer.py`](../tests/test_optimizer.py).
   Pure-function tests, no DB or network. Existing tests are short
   templates — copy and adapt.

4. **Document the new mode** in `docs/optimizer.md` (when that doc
   lands; the optimizer module docstring is the temporary source of
   truth).

---

## Adding a new HTTP endpoint

1. **Add the route to [`api/main.py`](../api/main.py).** Keep the handler
   thin: validate inputs via Pydantic, push logic into a separate module.
   Existing routes are 5–10 lines each.

2. **Define request/response models in [`api/contracts.py`](../api/contracts.py).**
   Don't put logic-only types there — `contracts.py` is for shapes that
   cross the HTTP boundary or the optimizer/orchestrator boundary. The
   `BudgetStatus` / `LiveSnapshot` models are good references.

3. **Implement the handler** with a dedicated module if it has any
   business logic. The orchestrator/budget/decisions split is the
   pattern to follow.

4. **Document it in [`docs/api.md`](./api.md)** with the request/response
   shape, status codes, and a curl example.

5. **Add tests in [`tests/test_endpoints.py`](../tests/test_endpoints.py)**
   using `fastapi.testclient.TestClient`. Mock the handler's dependencies
   with `unittest.mock.patch(..., new=AsyncMock(return_value=...))`. The
   `client` fixture already stubs out `init_db` and `load.configure`.

---

## Migrating contracts

[`api/contracts.py`](../api/contracts.py) is intentionally frozen. The
docstring at the top says so explicitly:

> These models are agreed at hour 1 and don't change.

The cost of breaking the contract is a coordinated rebuild across
every consumer: orchestrator, optimizer, every adapter, every test, the
dashboard, the load_balancer scripts, and any external client.

### Safe additions (do these freely)

- New optional fields on `CandidateSlot` with safe defaults (`None`,
  `0.0`, `""`, empty dict). The optimizer treats default values as
  "signal unavailable", so adding a field never breaks a consumer.
- New endpoints on `api/main.py`. Existing clients ignore them.
- New adapter modules. They mutate the same `CandidateSlot`; if a field
  doesn't exist yet, see "safe additions" above.

### Breaking changes (avoid)

- Renaming or removing a field on `CandidateSlot`, `Decision`, or
  `JobManifest`.
- Changing a `mode` enum value (e.g. dropping `naive`).
- Restructuring `Decision` (e.g. flattening `components`).
- Tightening a field type (e.g. `float | None` → `float`).

### Migration recipe (when unavoidable)

1. Add a deprecation comment in `contracts.py` flagging the field.
2. Ship the parallel old + new fields in the next release. Both
   populated by the relevant adapter / orchestrator path.
3. Remove the old field after every consumer is on the new one.

For a 24-hour hackathon: just don't break the contract. The cost-benefit
isn't there.

---

## Style and conventions

Pin these and you'll match the rest of the codebase.

| Rule | Why |
|---|---|
| `from __future__ import annotations` at the top of every Python file. | Lets us use modern type syntax (`list[X]`, `X \| None`) on Python 3.10. |
| `httpx.AsyncClient(timeout=30)` for all HTTP. Never `requests`. | The orchestrator and adapters are async; blocking calls would freeze the event loop. |
| Lazy-import optional SDKs inside the function that uses them. | A missing `cohere` SDK shouldn't break the rest of the agent on import. |
| Logger names follow `greenshift.<component>.<adapter>`. Example: `greenshift.adapter.energinet`. | One `logging.getLogger("greenshift").setLevel(...)` toggles the lot. |
| No mutable default args (`def f(x: list = []):`). | The classic Python footgun. Use `field(default_factory=list)` on dataclasses, `Field(default_factory=list)` on Pydantic. |
| Module docstrings always; function docstrings only when the *why* isn't obvious. | The codebase is small enough to read top-to-bottom — verbose doctrings just add noise. |

### File-level conventions

- One adapter per file. The file is named for the upstream
  (`energinet.py`, `vast_ai.py`), not the field it populates.
- Module-level constants are SCREAMING_SNAKE_CASE. Adapters use
  underscore-prefix names for internals (`_TTL`, `_FETCH_HOURS`,
  `_REGION_MAP`).
- Dataclasses for plain shapes (`CandidateSlot`, `LoadSnapshot`).
  Pydantic for shapes that cross HTTP (`Decision`, `JobManifest`).
- `async def` for everything that can do I/O. Helpers that are pure
  Python stay sync (e.g. `_renewable_share_pct`, `_percentile`).

### Test conventions

- One test file per concern: `test_adapters_*` for adapters,
  `test_endpoints.py` for FastAPI, `test_load.py` for the fleet, etc.
- Tests are self-contained — no shared fixtures except the autouse
  cache-bypass / state-reset ones documented in [testing.md](./testing.md).
- Tests must run with no env vars, no DB, no network.

---

## Cross-references

- The full request lifecycle: [architecture.md](./architecture.md).
- HTTP surface and response shapes: [api.md](./api.md).
- Internal modules (budget, decisions, fleet, cache, db):
  [internals.md](./internals.md).
- Test patterns and how to write new ones: [testing.md](./testing.md).
- Operator workflow (prewarm, init_db, run): the README in repo root.
