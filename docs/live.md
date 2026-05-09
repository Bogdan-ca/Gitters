# Live Energy-Map Snapshot

`api/live.py` powers the live energy map of Europe rendered by the
GreenShift dashboard. It wraps the orchestrator's hydration pipeline in a
zero-job-cost path: build one `CandidateSlot(region, current floor-hour)`
per region, run it through every adapter, project the result into a flat
`LiveRegionState` per region, and bundle the lot in a `LiveSnapshot`.

For request/response examples see [`api.md`](api.md). For
`LiveRegionState` and `LiveSnapshot` field-by-field definitions see
[`contracts.md`](contracts.md). For the per-adapter behavior referenced
below see [`adapters.md`](adapters.md).

## Endpoints

- `GET /live` — bundle, every region in one payload.
- `GET /live/{region}` — single-region projection, drawn from the same
  cache.

Both are served from `api/main.py`:

```python
@app.get("/live", response_model=LiveSnapshot)
async def live_snapshot() -> LiveSnapshot:
    return await live.snapshot()

@app.get("/live/{region}", response_model=LiveRegionState)
async def live_region(region: str) -> LiveRegionState:
    state = await live.snapshot_one(region)
    if state is None:
        raise HTTPException(status_code=404, detail=f"unknown region: {region}")
    return state
```

`/live/{region}` is intentionally a thin filter on the bundled snapshot —
calling `/live/DE` then `/live/FR` (within the cache TTL) reuses one
hydration pass. There is no per-region cache key.

## Data shape

```python
class LiveSnapshot(BaseModel):
    fetched_at: datetime
    regions: list[LiveRegionState]
```

`fetched_at` is the wall-clock UTC time when this snapshot was hydrated
(not the slot's `as_of`). For the per-region field inventory see
[`contracts.md`](contracts.md); the high-level grouping is:

- **Identity**: `region`, `display_name`, `lat`, `lng`, `as_of`.
- **Carbon**: `intensity_g_per_kwh`, `intensity_source`, `fossil_pct`,
  `intensity_index` (GB only), `stale`.
- **Wholesale price**: `day_ahead_price_eur_per_mwh`,
  `is_negative_price`, `is_low_price`, `system_price_eur_per_mwh`
  (GB only).
- **Generation mix (MW)**: `wind_mw`, `solar_mw`, `nuclear_mw`,
  `fossil_mw`, `total_generation_mw`, `renewable_share_pct` (derived).
- **Weather**: `wind_speed_ms`, `cloud_cover_pct`, `solar_ghi_w_m2`,
  `weather_narrative`, `weather_source`.
- **Cloud / GPU pricing**: `spot_price_usd_per_hour`,
  `gpu_spot_price_usd_per_hour`, `gpu_provider`, `gpu_model`,
  `hetzner_price_eur_per_hour`, `gcp_price_usd_per_hour`.
- **DE-only**: `subregion_intensity` keyed by TSO control zone label.

## Internal flow

```python
async def _hydrate_current_hour() -> LiveSnapshot:
    region_map = regions()
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    slots = [CandidateSlot(region=code, start_time=now) for code in region_map]
    for adapter in all_adapters():
        try:
            slots = await adapter.hydrate(slots)
        except Exception as exc:
            log.warning("live: adapter %s failed: %s", adapter.name, exc)
    states = [_to_region_state(s, region_map[s.region]) for s in slots]
    states.sort(key=lambda r: r.region)
    return LiveSnapshot(fetched_at=datetime.now(timezone.utc), regions=states)
```

Three steps:

1. **Build slots.** Read `regions.json` once via `regions()`, build one
   `CandidateSlot(region=code, start_time=now-floor-hour)` per region.
2. **Hydrate.** Run every adapter from `all_adapters()` against the list,
   in declared order. Each adapter mutates only the fields it owns; on
   exception, the adapter's contribution is skipped and the slot keeps
   the defaults (sometimes `stale=True`).
3. **Project.** Map each slot into a `LiveRegionState` via
   `_to_region_state`, joining `lat` / `lng` / `display_name` from the
   region table. Sort by region code so the dashboard order is stable.

## 60-second in-memory TTL cache

```python
_TTL_SECONDS = 60
_LOCK = asyncio.Lock()
_CACHE: dict[str, tuple[float, LiveSnapshot]] = {}

async def snapshot() -> LiveSnapshot:
    key = "all"
    loop = asyncio.get_running_loop()
    now_ts = loop.time()
    cached = _CACHE.get(key)
    if cached and (now_ts - cached[0]) < _TTL_SECONDS:
        return cached[1]
    async with _LOCK:
        cached = _CACHE.get(key)
        if cached and (now_ts - cached[0]) < _TTL_SECONDS:
            return cached[1]
        fresh = await _hydrate_current_hour()
        _CACHE[key] = (loop.time(), fresh)
        return fresh
```

The pattern is the standard double-checked lock for asyncio:

1. Read the cache without locking. If the entry is fresh, return it.
2. Otherwise, acquire `_LOCK`, then re-read the cache. This second read
   handles the race where two requests both saw the cache as stale and
   queued for the lock — only the first one will actually re-hydrate;
   the second sees the fresh entry the first wrote.
3. If still stale, hydrate, write, return.

The clock used is `loop.time()` (monotonic, asyncio-aware) rather than
`time.time()`, so wall-clock skew can't trigger spurious refreshes.

### Why this exists

The dashboard polls `/live` aggressively (every few seconds) to keep the
map fresh. Without coalescing, every poll would walk every adapter. Each
adapter usually has its own SQLite cache, so the second poll is much
faster than the first, but `_LOCK` collapses concurrent polls into a
single hydration pass — you don't pay even the SQLite roundtrips per
client.

### Interaction with the per-adapter SQLite cache

Two cache layers, two TTLs, two purposes:

| Layer                    | TTL      | Scope                        | Purpose                                                    |
| ------------------------ | -------- | ---------------------------- | ---------------------------------------------------------- |
| In-memory `_CACHE` here  | 60 s     | This Python process          | Coalesce concurrent / sub-minute dashboard polling.        |
| Per-adapter SQLite cache | minutes–hours | Across processes        | Avoid re-fetching upstream APIs across `POST /jobs`, `prewarm_cache`, and `/live`. |

A `prewarm_cache` script run filling SQLite means the next `/live` after
the in-memory cache expires only takes ~50–200ms even on a cold Python
process. Hot in-memory hits are sub-millisecond.

## Renewable-share derivation

```python
def _renewable_share_pct(slot: CandidateSlot) -> float:
    if slot.total_generation_mw <= 0:
        return 0.0
    pct = 100.0 * (slot.wind_mw + slot.solar_mw) / slot.total_generation_mw
    return max(0.0, min(100.0, pct))
```

Properties:

- Returns `0.0` (not an error, not a sentinel) when no generation-mix
  data is present. The map's color ramp treats 0% as "unknown / no data"
  visually, which is the same color as "no renewables".
- Clamped to `[0, 100]`. Defends against TSO data that sometimes posts
  `wind_mw + solar_mw > total_generation_mw` due to settlement-vs-realtime
  inconsistencies in the source feeds.

This field is recomputed in the projection layer rather than stored on
`CandidateSlot`, because the optimizer doesn't use it (`optimizer.py`
re-derives the same condition through `_has_high_renewable_share`).

## Why `lat` / `lng` / `display_name` are inlined

`LiveRegionState` carries the coordinates inline:

```python
LiveRegionState(
    region="DE",
    display_name="Germany",
    lat=51.1657,
    lng=10.4515,
    ...
)
```

A Leaflet, Mapbox GL, or pydeck layer can read the JSON response directly
and project tiles onto a map without a second request to a region table
or a client-side join against `regions.json`. Empirically: dashboard
authors always do this anyway, and inlining six floats per region for
~10 regions costs maybe 200 bytes of JSON. The cost is trivial compared
to the request-shape simplification.

## `intensity_index` (GB-only categorical)

```python
intensity_index=slot.gb_intensity_index or None,
```

The UK NESO Carbon Intensity API returns a categorical grading per
half-hour: `very low | low | moderate | high | very high`. This is
distinct from the numeric `intensity_g_per_kwh` and gives a useful
categorical hue for the GB tile in the map.

The field is populated only by `UKCarbonIntensityAdapter`, which mutates
GB exclusively; for every other region `gb_intensity_index` stays the
empty string, and `_to_region_state` projects that to `None` rather than
`""` so JSON consumers can use a falsy check.

## Performance

Cold cache (first `/live` after process boot, no adapters' SQLite caches
warm):

- Empty `.env` (no API keys): every adapter that requires creds skips,
  ElectricityMaps free-tier serves one zone, all others use fallback
  intensities. Total: ~1 second.
- Typical `.env` (Open-Meteo, ENTSO-E, Energy-Charts, NESO, Hetzner —
  all no-auth or free-tier): every adapter in the chain runs a real
  HTTP request. Total: ~1–3 seconds.
- Full `.env` with paid tiers and SQLite cache warm: most adapters
  short-circuit on cache. Total: ~100–300ms.

Warm cache (within `_TTL_SECONDS = 60`): sub-100ms response, dominated
by serialization. Concurrent requests within the TTL collapse onto the
same `await` via `_LOCK`.

## Operational notes

- **Resilience floor.** The endpoint always returns 6+ regions (the
  rows in `regions.json`) even when **zero** API keys are configured.
  Adapters silent-skip on missing creds; the slot keeps default
  values (intensity falls back to a static per-region constant inside
  `ElectricityMapsAdapter`'s fallback branch, fossil_pct stays 0,
  weather and pricing fields stay null).
- **More keys → fewer fallbacks.** As `.env` grows, the count of
  regions whose `intensity_source` is non-`fallback` grows. A useful
  health metric for the demo: count regions where `intensity_source ==
  "electricitymaps"` or `"entsoe_derived"` vs `"fallback"`.
- **Stale flag.** Adapters set `slot.stale = True` when the data they
  served is older than they'd like (e.g. ElectricityMaps cache hit
  beyond freshness, or NESO data missing for the current half-hour).
  `_to_region_state` propagates the flag verbatim. The dashboard hatches
  stale tiles to flag them visually.
- **GB system price.** `system_price_eur_per_mwh` is populated only
  for GB by `ElexonBMRSAdapter` (the imbalance / system price published
  post-settlement). Other regions return `None`.

## Examples

### `GET /live`

```bash
curl -s http://localhost:8000/live | jq '.regions[] | {region, intensity_g_per_kwh, intensity_source, renewable_share_pct, is_negative_price}'
```

### `GET /live/{region}`

```bash
curl -s http://localhost:8000/live/DE
```

### `httpx` async polling

```python
import asyncio
import httpx

async def poll():
    async with httpx.AsyncClient(base_url="http://localhost:8000", timeout=10) as client:
        while True:
            r = await client.get("/live")
            r.raise_for_status()
            snap = r.json()
            for region in snap["regions"]:
                print(
                    region["region"],
                    f"{region['intensity_g_per_kwh']:.0f} g/kWh",
                    f"{region['renewable_share_pct']:.0f}% renew",
                    "neg!" if region["is_negative_price"] else "",
                )
            await asyncio.sleep(30)  # well within the 60s TTL

asyncio.run(poll())
```

## See also

- [`api.md`](api.md) — endpoint surface and curl/httpx examples.
- [`contracts.md`](contracts.md) — `LiveRegionState` /
  `LiveSnapshot` field definitions.
- [`adapters.md`](adapters.md) — what populates each slot field.
- [`architecture.md`](architecture.md) — how `/live` fits next to
  `/jobs` in the overall system.
