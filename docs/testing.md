# Testing

Test suite layout, the patterns each file shares, and how to add a new
test for the kind of code you're touching.

The whole suite runs in well under a second on a laptop. There is **no**
network, **no** DB, and **no** API key required.

```bash
pytest tests/ -v
```

---

## Layout

| File | Tests | Covers |
|---|---|---|
| [`tests/test_optimizer.py`](../tests/test_optimizer.py) | 7 | Pure-function optimizer core, no I/O. |
| [`tests/test_endpoints.py`](../tests/test_endpoints.py) | 12 | FastAPI surface (`/healthz`, `/jobs`, `/budgets`, `/decisions`, `/load`, `/live`). |
| [`tests/test_live.py`](../tests/test_live.py) | 8 | Live snapshot module: TTL caching, snapshot_one, renewable share, adapter-failure resilience. |
| [`tests/test_adapters_grid.py`](../tests/test_adapters_grid.py) | 27 | Grid-data and government-data adapters. |
| [`tests/test_adapters_pricing.py`](../tests/test_adapters_pricing.py) | 25 | Cloud and GPU pricing adapters. |
| [`tests/test_adapters_weather.py`](../tests/test_adapters_weather.py) | 16 | Weather adapters (5 sources). |
| [`tests/test_agent_fallback.py`](../tests/test_agent_fallback.py) | 9 | Multi-provider LLM chain, fall-through, response validation. |
| [`tests/test_load.py`](../tests/test_load.py) | 10 | Fleet simulator: capacity, saturation, chaos, release. |

(Counts come from `grep -c "^def test_\|^async def test_" tests/*.py`.
Run `pytest --collect-only` for an authoritative current number.)

### `test_optimizer.py` — 7 tests

Pure-function smoke tests for the deterministic optimizer core. No DB,
no network, no API key. The original 7 tests that shipped with the
scaffold; new optimizer modes should land here. Covers `optimize`
return shape, determinism, mode-specific selection rules, the
renewable-share discount, negative-price zeroing, and filtered-mode
fallback to the global minimum.

### `test_endpoints.py` — 12 tests

`fastapi.testclient.TestClient` against `api/main.py`. Every endpoint
is exercised at least once; the orchestrator / budget / decisions /
live / load layers are mocked at the call site with `AsyncMock`. The
`client` fixture replaces the lifespan handler with a noop so `init_db`
and `load.configure` are not invoked. Covers happy-path responses, 404
/ 422 / 503 status codes, and query-param plumbing.

### `test_live.py` — 8 tests

`api/live.py`. The TTL cache is reset between tests via an autouse
fixture (`live._CACHE.clear()`). Adapters are replaced with three
synchronous fakes — `_NoopAdapter`, `_MixAdapter`, `_FailingAdapter` —
to exercise cache hit/miss across the TTL boundary, renewable-share
computation, and adapter-failure resilience.

### `test_adapters_grid.py` — 27 tests

Grid-data and government-data adapters: UK Carbon Intensity (NESO),
Elexon BMRS, Energy-Charts, Energinet, RTE éCO2mix, REE Spain, SMARD,
Climate TRACE. Patches `httpx.AsyncClient` at each adapter module path
with a `_SharedMockAsyncClient` that preserves response ordering across
multiple constructions (some adapters open one client per call —
SMARD's index + series, Energinet's actual + forecast).

### `test_adapters_pricing.py` — 25 tests

Cloud-pricing adapters (AWS Pricing Bulk, Azure Retail, GCP, Hetzner)
and GPU-pricing adapters (Vast.ai, RunPod, Lambda Labs). Each adapter
has env-var-skip, happy-path, error-skip, and "doesn't overwrite a
populated field" cases. The cheapest-wins logic for GPUs is
specifically tested (`test_vast_only_overwrites_when_strictly_cheaper`).

### `test_adapters_weather.py` — 16 tests

Weather adapters: Open-Meteo (primary, no auth), Visual Crossing,
OpenWeatherMap, Tomorrow.io, NASA POWER. Covers unit conversions
(km/h → m/s for Visual Crossing), bucket alignment (3-hour for OWM),
NASA POWER's climatological-median fallback for future slots, and the
universal "missing key → silent skip" path.

### `test_agent_fallback.py` — 9 tests

Multi-provider LLM chain in `api/agent.py`. Order: Gemini → Groq →
Cerebras → Mistral → OpenRouter → Cloudflare → Cohere → OpenAI →
templated fallback. Each `_try_<provider>` is patched with an
`AsyncMock`; the chain itself is the unit under test.

### `test_load.py` — 10 tests

Fleet simulator. The module owns a process-global `_TRACKER`; the
autouse fixture wipes its `_state` between tests
(`_TRACKER._state.clear()`). Covers `configure` idempotence, the
acceptance / saturation / chaos paths, the `_release` decrement,
`snapshot` ordering, env-var capacity overrides, and the percentile
helper.

---

## Test-writing patterns

These patterns are shared across files. Match them when you add a new
test — divergence makes the suite hard to maintain.

### `sys.path` boilerplate

Every test file starts with:

```python
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
```

This lets `pytest tests/` work without installing the package or
setting `PYTHONPATH` — the test imports `from api...` directly. Keep it.

### Bypassing the SQLite cache (autouse)

Every adapter test bypasses `cache.cached_fetch` so SQLite is never
touched. Two equivalent forms — pick whichever is already in the file
you're editing:

```python
# test_adapters_grid.py — patch the cache module directly.
@pytest.fixture(autouse=True)
def _bypass_cache():
    async def bypass(key, ttl, fetcher):
        return await fetcher()
    with patch("api.adapters.cache.cached_fetch", side_effect=bypass):
        yield


# test_adapters_pricing.py / test_adapters_weather.py — same effect via monkeypatch.
@pytest.fixture(autouse=True)
def _bypass_cache(monkeypatch):
    async def passthrough(key, ttl, fetcher):
        return await fetcher()
    from api.adapters import cache as cache_mod
    monkeypatch.setattr(cache_mod, "cached_fetch", passthrough)
```

Every adapter does `from api.adapters import cache` and then calls
`cache.cached_fetch(...)`. Patching the module attribute catches that
call site at runtime — no need to patch each adapter individually.

### `_MockAsyncClient` for httpx

Adapters open `httpx.AsyncClient(timeout=30)` as an async context
manager. The standard mock (verbatim from `test_adapters_pricing.py`):

```python
class _MockAsyncClient:
    def __init__(self, responses, raise_on=None):
        self._responses = responses if isinstance(responses, list) else [responses]
        self._idx = 0
        self._raise_on = raise_on

    def __call__(self, *args, **kwargs):  # accepts timeout=, auth=, headers=
        return self

    async def __aenter__(self): return self
    async def __aexit__(self, *args): return None

    async def _maybe_raise(self):
        if isinstance(self._raise_on, int) and self._idx == self._raise_on:
            self._idx += 1
            import httpx
            raise httpx.HTTPError("test error")

    async def get(self, *args, **kwargs):
        await self._maybe_raise()
        r = self._responses[min(self._idx, len(self._responses) - 1)]
        self._idx += 1
        return r

    async def post(self, *args, **kwargs):
        await self._maybe_raise()
        r = self._responses[min(self._idx, len(self._responses) - 1)]
        self._idx += 1
        return r


def _make_client_factory(responses, raise_on=None):
    client = _MockAsyncClient(responses, raise_on=raise_on)
    def factory(*args, **kwargs):
        return client
    return factory
```

`__call__` lets the **same instance** stand in for both the class
(`httpx.AsyncClient(timeout=30)` returns it) and the context manager
(`async with ...`). The `_idx` cursor advances across every `get`/`post`
so a single test can script a sequence of responses.

### Patching `httpx.AsyncClient` at the **adapter module path**

Always:

```python
with patch("api.adapters.energinet.httpx.AsyncClient", new=factory):
    await adapter.hydrate([slot])
```

Never:

```python
with patch("httpx.AsyncClient", new=factory):  # WRONG
    ...
```

Why: every adapter does `import httpx` at module load, which binds the
name in the adapter's own namespace. Patching `httpx.AsyncClient`
globally has unpredictable interaction with the import cache. Patching
the adapter's bound reference is the targeted change.

### `monkeypatch.setenv` / `delenv` for env-keyed adapters

Most paid-API adapters skip on missing keys. Test both branches:

```python
def test_vast_skips_when_key_unset(monkeypatch):
    monkeypatch.delenv("VAST_AI_API_KEY", raising=False)
    ...

def test_vast_populates_cheapest_per_country(monkeypatch):
    monkeypatch.setenv("VAST_AI_API_KEY", "test")
    ...
```

`raising=False` matters — most of these env vars are not set in CI,
and a default `delenv` would raise `KeyError`.

### `pytest.mark.asyncio`

The project pins `pytest-asyncio>=0.23` ([`requirements.txt`](../requirements.txt)).
`asyncio_mode` is **strict** by default, so every async test must be
explicitly marked with `@pytest.mark.asyncio`. Forgetting the marker
gives a `PytestUnhandledCoroutineWarning`. The pricing and weather
suites use a different idiom — sync test functions calling
`asyncio.run(coro)` via a `_run = asyncio.run` helper. Both are valid;
pick whichever matches the file you're editing.

### `_PROVIDERS` snapshot-at-import-time gotcha

`api.agent._PROVIDERS` is built at module-import time from direct
function references — `[("gemini", _try_gemini), ...]`. If you
`monkeypatch.setattr(agent, "_try_gemini", new_mock)`, the entry in
`_PROVIDERS` still points at the **original** function. Rebuild
`_PROVIDERS` after monkeypatching:

```python
def _patch_all_providers_to_none(monkeypatch):
    mocks = {}
    for name in _TRY_FUNCS:
        m = AsyncMock(return_value=None)
        monkeypatch.setattr(agent, name, m)
        mocks[name] = m
    new_chain = [(n.removeprefix("_try_"), mocks[n]) for n in _TRY_FUNCS]
    monkeypatch.setattr(agent, "_PROVIDERS", new_chain)
    return mocks
```

`test_agent_fallback.py` does exactly this — copy verbatim if you're
adding a new provider test.

### State resets

Two modules own process-global state that leaks across tests. Reset
both with autouse fixtures: `test_load.py` clears `_TRACKER._state`
before/after each test, and `test_live.py` clears `live._CACHE`. Without
these, the order in which pytest runs tests changes behaviour —
pollution from one test contaminates the next.

---

## Running

```bash
# Full suite, full output. Sub-second on a modern laptop.
pytest tests/ -v

# Single test by path.
pytest tests/test_adapters_grid.py::test_uk_ci_populates_gb_slots_with_actual_when_present -v

# By keyword (run every test matching "energinet").
pytest -k energinet

# Short tracebacks, useful for "what broke?" iterations.
pytest --tb=short

# Stop on first failure.
pytest -x

# Just the optimizer (the smallest, fastest scope).
pytest tests/test_optimizer.py -v
```

`pytest-asyncio` is installed via `requirements.txt`. No other test
deps needed.

---

## What's NOT tested

Known gaps. Listed here so they're visible — patches welcome.

- **ENTSO-E generation/prices token path.** Adapters silent-skip when
  `ENTSOE_TOKEN` is unset; only the silent-skip branch is covered. The
  real parsing path would need to fixture the entsoe-py SDK.
- **The Streamlit dashboard.** Pure UI; smoke-test with
  `streamlit run dashboard/app.py`.
- **CAISO and Statnett adapters.** Added late; no dedicated test
  module. Exercised indirectly via the live snapshot fakes.
- **Real network calls.** By design — the suite must run offline.
- **`prewarm_cache.py`.** Thin orchestrator over `all_adapters()`; the
  adapter tests cover the parts that matter.
- **`_migrate_regions_cloud_columns` / `_backfill_regions_cloud_columns`.**
  Exercised only end-to-end via `init_db()`; no targeted unit test.

---

## Adding a test

The easy path: pick the closest existing test as a template; copy and
adapt.

| You're touching… | Add to… | Template to copy |
|---|---|---|
| A new grid / government adapter | `tests/test_adapters_grid.py` | `test_uk_ci_populates_gb_slots_with_actual_when_present` |
| A new cloud pricing adapter | `tests/test_adapters_pricing.py` | `test_aws_bulk_picks_min_on_demand_price` |
| A new GPU pricing adapter | `tests/test_adapters_pricing.py` | `test_vast_populates_cheapest_per_country` |
| A new weather adapter | `tests/test_adapters_weather.py` | `test_openmeteo_populates_wind_and_cloud` |
| A new optimizer mode | `tests/test_optimizer.py` | `test_negative_price_mode_prefers_negative_price_slot` |
| A new HTTP endpoint | `tests/test_endpoints.py` | `test_get_budget_returns_status` |
| A new LLM provider | `tests/test_agent_fallback.py` | `test_first_provider_in_chain_wins` |
| Fleet-simulator behaviour | `tests/test_load.py` | `test_record_assignment_rejects_when_saturated` |

### Minimum bar for a new adapter test

For each new adapter, ship at least these four cases. The grid suite is
the reference — every adapter there has all four:

1. **Happy path:** with valid env vars and a successful HTTP response,
   the expected slot fields are populated.
2. **Skip on unset env var** (when applicable): with the env var
   deleted, no HTTP call is made and no slot field is mutated.
3. **Region scoping** (when applicable): only the regions the adapter
   claims are mutated. Slots in other regions keep their defaults.
4. **Silent-skip on HTTP error:** with the upstream raising, the
   adapter does **not** raise; slot fields stay at their defaults.

### Worked example: adapter test

Hypothetical `MyAdapter` populating `intensity_g_per_kwh` for `IT-NORD`:

```python
@pytest.mark.asyncio
async def test_myadapter_populates_it_nord():
    from api.adapters.myadapter import MyAdapter

    payload = {"value": 250.0, "region": "IT-NORD"}
    slot_time = datetime(2026, 5, 9, 15, 0, tzinfo=timezone.utc)
    slot = CandidateSlot(region="IT-NORD", start_time=slot_time)

    with patch(
        "api.adapters.myadapter.httpx.AsyncClient",
        new=_client_factory(_mock_response(payload)),
    ):
        adapter = MyAdapter(regions_map={"IT-NORD": {}})
        await adapter.hydrate([slot])

    assert slot.intensity_g_per_kwh == 250.0
    assert slot.intensity_source == "myadapter"
```

For new endpoints, add to `test_endpoints.py` with a mocked dependency:

```python
def test_get_my_endpoint_returns_payload(client):
    with patch("api.mymodule.fetch", new=AsyncMock(return_value={"ok": True})):
        resp = client.get("/myendpoint")

    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
```

---

## Cross-references

- Modules under test: [internals.md](./internals.md).
- Adapter protocol and lifecycle: [development.md → Adding a new data adapter](./development.md#adding-a-new-data-adapter).
- Request flow context: [architecture.md](./architecture.md).
