# Optimizer

The deterministic optimizer at `api/optimizer.py` is the heart of GreenShift.
Given a list of hydrated `CandidateSlot` objects and a `JobManifest`, it
returns the chosen slot and a full per-slot trace. It is a pure function:
same inputs in, same outputs out, no I/O, no clock reads, no LLM calls.

This document describes what every line of `optimize()` actually does and
what each constant means. For request/response shapes around the optimizer
see [`api.md`](api.md). For the data sources that populate slot fields see
[`adapters.md`](adapters.md).

## Pure-function contract

```python
def optimize(
    candidates: list[CandidateSlot],
    job: JobManifest,
    region_load: dict[str, float] | None = None,
) -> tuple[CandidateResult, list[CandidateResult]]:
```

Properties enforced by tests in `tests/test_optimizer.py`:

- **Deterministic.** `optimize(slots, job) == optimize(slots, job)` for any
  fixed inputs, and the per-slot trace is byte-identical between calls
  (`test_optimize_is_deterministic`).
- **No I/O.** No filesystem, no network, no DB, no time lookups, no LLM
  calls. The orchestrator is responsible for hydrating the slots before
  calling `optimize`.
- **Total.** Every mode returns a result for every non-empty candidate
  list. Filtered modes (`curtailment_only`, `negative_price`) fall back to
  the global minimum if their hard filter rejects every slot, so the API
  always has something to return. Only `optimize([], job)` raises
  (`ValueError`).
- **Trace is ground truth.** The natural-language explanation produced by
  `api/agent.py` is allowed to read fields from the trace and nothing else.
  See "Why the LLM has no override authority" below.

## Constants

These are the trade-offs slide values, encoded once in
`api/optimizer.py` so the demo and the production path agree.

| Constant                         | Value     | Meaning                                                                |
| -------------------------------- | --------- | ---------------------------------------------------------------------- |
| `NETWORK_KWH_PER_GB`             | `0.06`    | Energy per GB transferred (Aslan et al. 2018).                         |
| `COLD_START_KWH`                 | `0.01`    | Fixed cost of starting a new container in a different region.          |
| `GAS_MARGINAL_GCO2_PER_KWH`      | `490.0`   | IEA gas-on-margin proxy. Used when fossil share is high.               |
| `FOSSIL_PCT_THRESHOLD`           | `20.0`    | When `fossil_pct > 20`, swap grid average for gas marginal.            |
| `RENEWABLE_HEURISTIC_FOSSIL_MAX` | `20.0`    | (Currently unused as a gate — kept for documentation parity.)          |
| `RENEWABLE_HEURISTIC_SHARE`      | `0.5`     | "High renewable" when wind+solar exceed 50% of total generation.       |
| `RENEWABLE_DISCOUNT`             | `0.3`     | Soft curtailment discount: keep 30% of execution carbon, not 0%.       |
| `CURTAILMENT_ONLY_FOSSIL_MAX`    | `25.0`    | Slots above this fossil share are disqualified in `curtailment_only`. |
| `LOAD_PENALTY_MAX`               | `0.40`    | At 100% utilization, ranking score is multiplied by 1.40 (soft only). |

Two of these deserve a line on the slide:

- `RENEWABLE_DISCOUNT = 0.3` is intentionally **non-zero**. A renewable-rich
  hour is not the same as a curtailment hour: even when wind and solar
  dominate the local mix, fossil units may still be on margin somewhere on
  the interconnector. We discount, we don't claim free energy.
- `GAS_MARGINAL_GCO2_PER_KWH = 490` is described in code as an upper
  bound. We're explicit that the marginal estimator overcounts in zones
  with coal still on margin and undercounts in zones with old gas peakers;
  it is a defensible single number, not a precise one.

## The marginal estimator

```python
def marginal_intensity(grid_average: float, fossil_pct: float) -> float:
    if fossil_pct > FOSSIL_PCT_THRESHOLD:
        return GAS_MARGINAL_GCO2_PER_KWH
    return grid_average
```

Decision rule: when fossil share exceeds 20%, the marginal generator is
almost certainly gas (sometimes coal, but gas is the conservative single
proxy). Use the IEA gas-on-margin number instead of the grid average,
because the **average** intensity reflects what's *already* on the wire,
while the **marginal** intensity is what the *new* kWh GreenShift schedules
will cost. They diverge sharply in mixed-mix zones like DE; they agree in
fossil-free zones like NO2 / FR off-peak, where `fossil_pct ≤ 20%` keeps
the grid average.

This is why `naive` mode uses the raw `intensity_g_per_kwh` and `honest`
mode goes through `marginal_intensity` — that is the headline difference
the waterfall slide visualizes.

## The renewable-share heuristic

```python
def _has_high_renewable_share(slot: CandidateSlot) -> bool:
    if slot.total_generation_mw <= 0:
        return False
    return (slot.wind_mw + slot.solar_mw) > RENEWABLE_HEURISTIC_SHARE * slot.total_generation_mw
```

Returns `True` only when generation-mix data is *present* (some adapter
populated `total_generation_mw`) **and** wind+solar exceed 50% of total
generation. If no adapter populated the mix (e.g. ENTSO-E gen call failed,
no SMARD/REE/RTE override), this returns `False` and the slot does not
qualify for the discount — silent absence does not get rewarded.

Used in two places:

1. In `score_slot` for `honest` mode to scale execution carbon by
   `RENEWABLE_DISCOUNT = 0.3`.
2. In `_filter_passes` for `curtailment_only` mode as one of the two
   ways a slot can pass the hard filter (the other being the legacy
   `curtailment_mwh > 0` signal).

## The four modes

The branch logic lives in `score_slot`, `_filter_passes`, and `optimize`.
Read together, the modes are:

### `naive` — strawman baseline

```python
if job.mode == "naive":
    execution_g = job.estimated_kwh * slot.intensity_g_per_kwh
    return CandidateResult(
        slot=slot,
        execution_g=execution_g,
        transfer_g=0.0,
        coldstart_g=0.0,
        total_g=execution_g,
        naive_g=execution_g,
        ...
    )
```

The strawman path. It deliberately:

- uses the **raw grid average** (no marginal correction),
- ignores **transfer carbon** (cross-region data movement is free),
- ignores **coldstart carbon** (warm-up energy is free),
- has no concept of negative prices or renewable shares.

The optimizer's selection rule for `naive` is `min(naive_g)`. This number
is what every other mode *subtracts from* when computing
`Decision.honest_savings_g = max(naive_g) - best.total_g`. The naive mode
exists precisely so the waterfall has a baseline to subtract from. It is
not recommended for real scheduling.

### `honest` — the production path

```python
intensity = marginal_intensity(slot.intensity_g_per_kwh, slot.fossil_pct)
naive_g = job.estimated_kwh * slot.intensity_g_per_kwh

if slot.is_negative_price:
    execution_g = 0.0
elif _has_high_renewable_share(slot):
    execution_g = RENEWABLE_DISCOUNT * job.estimated_kwh * intensity
else:
    execution_g = job.estimated_kwh * intensity

same_region = slot.region == job.source_region
transfer_g  = 0.0 if same_region else job.data_size_gb * NETWORK_KWH_PER_GB * intensity
coldstart_g = 0.0 if same_region else COLD_START_KWH * intensity
total_g     = execution_g + transfer_g + coldstart_g
```

The honest path applies, in order:

1. **Marginal correction** via `marginal_intensity()`.
2. **Negative-price short-circuit.** When the day-ahead market clears
   below zero, generators are paying consumers to take the kWh — the load
   GreenShift schedules is not displacing any other consumer. Execution
   carbon is set to zero. (Note this still leaves transfer/coldstart
   non-zero if the slot is cross-region.)
3. **Renewable-share discount.** When the generation mix says wind+solar
   dominate, scale execution carbon by `RENEWABLE_DISCOUNT = 0.3`. We
   don't go to zero — the kWh is *mostly* clean, not certified clean.
4. **Cross-region surcharges.** When `slot.region != job.source_region`,
   add `data_size_gb * NETWORK_KWH_PER_GB * intensity` for the transfer
   and `COLD_START_KWH * intensity` for the cold start.

The optimizer's selection rule for `honest` is `min(total_g)` (with the
optional load tiebreaker described below).

### `curtailment_only` — hard filter to renewable-rich slots

`_filter_passes` for this mode:

```python
if mode == "curtailment_only":
    if slot.curtailment_mwh > 0:
        return True
    if slot.fossil_pct >= CURTAILMENT_ONLY_FOSSIL_MAX:
        return False
    return (slot.wind_mw + slot.solar_mw) > 0
```

A slot passes if **either**:

- the legacy curtailment signal is positive (`curtailment_mwh > 0`), or
- fossil share is below 25% **and** there is some wind or solar in the mix.

If no slot passes, fall back to the unfiltered set so the API still
returns a decision. The caller can detect the fallback by checking
whether the chosen slot's `curtailment_active` flag is true.

Within the eligible set the selection rule is `min(total_g)`, scored
through the same `score_slot` path used by `honest`.

### `negative_price` — hard filter to negative-clearing slots

`_filter_passes`:

```python
if mode == "negative_price":
    return slot.is_negative_price
```

Only slots flagged by the day-ahead price adapter (typically
`api/adapters/entsoe_prices.py` or Energy-Charts) survive. Inside
`score_slot` the same `is_negative_price` flag drives `execution_g = 0`,
so the chosen slot's total is just the cross-region transfer/coldstart
overhead (zero if same-region).

The fallback rule is the same as for `curtailment_only`: if no slot is
flagged negative-price, fall back to the unfiltered min.

`tests/test_optimizer.py::test_negative_price_mode_prefers_negative_price_slot`
exercises this end-to-end: an FR slot at 80 g/kWh and an ES slot at 200
g/kWh both qualify in `honest`, but in `negative_price` only the
ES slot (which has `is_negative_price=True`) survives the filter, and its
execution carbon is zeroed out, so ES wins outright.

## Worked example: `honest` mode on three slots

Inputs (from `tests/test_optimizer.py::make_slots` plus the default job):

| Region | grid avg (g/kWh) | fossil_pct | wind_mw | solar_mw | total_gen_mw | is_negative_price |
| ------ | ---------------- | ---------- | ------- | -------- | ------------ | ----------------- |
| `DE`   | 400              | 50         | 0       | 0        | 0            | false             |
| `FR`   | 80               | 10         | 0       | 0        | 0            | false             |
| `ES`   | 200              | 15         | 0       | 0        | 0            | false             |

Job: `estimated_kwh=10`, `data_size_gb=5`, `source_region=DE`, `mode=honest`.

Step 1 — marginal intensity (`marginal_intensity`):

- DE: `fossil_pct=50 > 20` → `intensity = 490` (gas-on-margin).
- FR: `fossil_pct=10 ≤ 20` → `intensity = 80` (grid average).
- ES: `fossil_pct=15 ≤ 20` → `intensity = 200` (grid average).

Step 2 — execution carbon. None of the three slots is negative-price; none
has generation-mix data, so `_has_high_renewable_share` returns `False`
for all three. Execution = `10 kWh * intensity`:

- DE: 10 * 490 = **4900 g**
- FR: 10 * 80  = **800 g**
- ES: 10 * 200 = **2000 g**

Step 3 — transfer + coldstart. `source_region=DE`, so DE is same-region
(zero overhead) and FR/ES are cross-region:

- DE: transfer=0, coldstart=0
- FR: transfer = `5 * 0.06 * 80` = **24 g**, coldstart = `0.01 * 80` = **0.8 g**
- ES: transfer = `5 * 0.06 * 200` = **60 g**, coldstart = `0.01 * 200` = **2 g**

Step 4 — totals:

| Region | execution | transfer | coldstart | **total** |
| ------ | --------- | -------- | --------- | --------- |
| DE     | 4900      | 0        | 0         | 4900      |
| FR     | 800       | 24       | 0.8       | **824.8** |
| ES     | 2000      | 60       | 2         | 2062      |

Step 5 — naive estimates (`estimated_kwh * grid_average`, no marginal
correction, no transfer):

- DE: 10 * 400 = **4000 g**
- FR: 10 * 80  = **800 g**
- ES: 10 * 200 = **2000 g**

Step 6 — selection. `min(total_g)` → **FR @ 824.8 g**.

Step 7 — what the orchestrator reports:

- `naive_estimate_g = max(naive_g) = 4000 g` (DE, the worst baseline).
- `honest_savings_g = 4000 − 824.8 = 3175.2 g`.

The waterfall slide shows the 3175.2 g delta — the gap between "naive
strawman with no marginal correction" and "honest pick after correction
and cross-region overhead".

## Soft load-spreading bias

```python
def _load_adjusted_score(result, region_load):
    if not region_load:
        return result.total_g
    util = max(0.0, min(1.0, region_load.get(result.slot.region, 0.0)))
    return result.total_g * (1.0 + LOAD_PENALTY_MAX * util)
```

`region_load` is an optional `{region: utilization}` map passed in by the
orchestrator. It is used in two complementary ways:

- **Hard filter** (`_load_filter`): drop slots whose region is at or above
  100% utilization. If every region is saturated, fall back to the
  unfiltered set so the optimizer still picks something — the LB
  simulator will then likely report a rejection, which the orchestrator
  surfaces by appending a note to the explanation.
- **Soft tiebreaker** (`_load_adjusted_score`): below 100% utilization,
  multiply the total by `1 + LOAD_PENALTY_MAX * util`. At 50% utilization
  a slot is scored as if it cost 20% more; at 100% it would cost 40% more
  (but `_load_filter` would have dropped it first).

The crucial property: **`result.total_g` is never altered**. The reported
carbon (in `Decision.components`) is the unbiased number; the bias only
affects ranking. Two slots within rounding distance of each other end up
spreading across the fleet, but the headline carbon claim is unaffected.

## Trade-offs the optimizer is explicit about

- The marginal estimator is documented as **an upper bound, not precise**.
  490 gCO2/kWh is the IEA gas-on-margin proxy; it ignores coal-on-margin
  zones (overcounts) and combined-cycle gas advantages (undercounts). It
  is one number, defensible, and used the same way everywhere.
- The renewable discount is **30%, not 0%**. Even when the local mix is
  wind+solar-heavy, the marginal kWh on the interconnector may still be
  fossil. We don't claim a clean kWh just because the local mix looks
  green.
- The negative-price short-circuit zeroes execution carbon. The
  justification is mechanical, not aspirational: when the wholesale price
  goes negative, no rational consumer is bidding against this load.
  Generators are paying to take the kWh; counting it against the job
  would imply we displaced someone who didn't exist.
- The load bias never alters reported carbon. Rankings include load,
  numbers don't.

## Why the LLM has no override authority

The LLM provider chain in `api/agent.py` is given:

- the chosen slot's full payload (region, time, intensity, fossil_pct,
  total_g, naive_g, weather narrative, GPU context),
- the 11 nearest slots by `total_g` (so 12 total, capped),
- the system prompt's hard rule: "You never decide which slot was chosen.
  The trace is ground truth. Use ONLY numbers, regions, and timestamps
  from the trace."

The LLM's output is a 2–3 sentence explanation and up to 3 rejected
alternatives. It does **not** influence which slot was selected, **does
not** alter `Decision.region` or any field of `Decision.components`, and
its response is validated for shape before being placed into the
`Decision`. If every provider fails or returns malformed JSON, a
deterministic templated string is returned instead — see
[`agent.md`](agent.md).

This separation is intentional: the optimizer is auditable, deterministic,
and unit-tested; the LLM is none of those things, so it is restricted to
the narration role.

## How the orchestrator uses the optimizer

From `api/orchestrator.py`:

```python
candidates = await _build_candidates(job)
candidate_regions = {c.region for c in candidates}
region_load = await load.utilization_map(candidate_regions)
best, trace = optimizer.optimize(candidates, job, region_load=region_load)
```

`_build_candidates` enumerates `(region, hour)` tuples capped at 240 slots
across at most 48 hours per region, then runs them through every adapter
in `api/adapters/__init__.py`. The optimizer is called once with the
hydrated batch; the trace it returns is then forwarded to the LLM and
written to the decision log as part of the `Decision` payload.

## Test coverage

`tests/test_optimizer.py` enforces the invariants this document describes:

| Test                                                  | Property                                                |
| ----------------------------------------------------- | ------------------------------------------------------- |
| `test_optimize_returns_best_and_trace`                | The trace covers every input and `best` is the minimum. |
| `test_optimize_is_deterministic`                      | Same input → byte-identical output.                     |
| `test_naive_mode_picks_min_naive`                     | `naive` selects on `naive_g`, not `total_g`.            |
| `test_negative_price_mode_prefers_negative_price_slot`| Negative-price slot wins; execution_g zeroed.           |
| `test_negative_price_mode_falls_back_when_no_negative_slots` | Fallback to unfiltered min works.                |
| `test_honest_mode_zeroes_execution_for_negative_price_slot` | Honest mode also zeros execution on negative price. |
| `test_renewable_share_heuristic_discounts_execution`  | 30% discount fires when mix data shows >50% renewables. |

Running them:

```bash
pytest tests/test_optimizer.py -v
```

These tests need no DB, no network, and no API keys — they exercise the
pure function in isolation, which is exactly the property the optimizer is
designed to preserve.

## See also

- [`api.md`](api.md) — the HTTP surface that calls `optimize()`.
- [`agent.md`](agent.md) — the narration layer that consumes the trace.
- [`adapters.md`](adapters.md) — how slot fields get populated.
- [`contracts.md`](contracts.md) — `CandidateSlot`, `CandidateResult`,
  `JobManifest`, `Decision` definitions.
