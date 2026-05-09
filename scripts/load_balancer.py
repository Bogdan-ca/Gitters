"""Load-balancer simulator (run in its own terminal).

Simulates a real production stream of incoming jobs hitting GreenShift.
Submits jobs concurrently against the running backend so the optimizer's
decisions, the per-region active-load tracker, and the budget ledger all
get exercised the way they would under live traffic.

The backend's ``/load`` endpoint is the source of truth for per-region
utilization — this process never assumes regional state, it just renders
what the API reports.

Patterns
--------
``--pattern steady``   constant Poisson arrivals at ``--rps``
``--pattern wave``     sinusoidal RPS — easy to see capacity ebb and flow
``--pattern burst``    quiet baseline punctuated by traffic spikes

Usage::

    # 1. backend running in another terminal
    uvicorn api.main:app --reload --port 8000

    # 2. this simulator in its own terminal
    python scripts/load_balancer.py --rps 4 --duration 120 --pattern wave
"""
from __future__ import annotations

import argparse
import asyncio
import math
import os
import random
import sys
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

DEFAULT_API = os.getenv("GREENSHIFT_API", "http://localhost:8000")

REGIONS = ["DE", "DK1", "ES", "RO", "FR"]
TEAMS = ["acme-research", "acme-platform"]
PRIORITIES = ["low", "medium", "high"]
MODES = ["honest", "honest", "honest", "negative_price", "curtailment_only"]
GPUS = [None, None, None, "A100"]

CSI = "\x1b["
CLEAR = f"{CSI}2J{CSI}H"
HOME = f"{CSI}H"
HIDE = f"{CSI}?25l"
SHOW = f"{CSI}?25h"


# --- traffic patterns -------------------------------------------------------


def _arrival_rate(pattern: str, base_rps: float, t: float) -> float:
    if pattern == "steady":
        return base_rps
    if pattern == "wave":
        # full cycle every 30s; 0.25x at trough, 1.75x at peak
        return base_rps * (1.0 + 0.75 * math.sin(2 * math.pi * t / 30.0))
    if pattern == "burst":
        # 6s burst every 20s at 4x base; 0.4x base in between
        phase = t % 20.0
        return base_rps * (4.0 if phase < 6.0 else 0.4)
    return base_rps


def _next_interval(rate_rps: float) -> float:
    rate = max(0.05, rate_rps)
    return random.expovariate(rate)


# --- job synth --------------------------------------------------------------


def _synth_job() -> dict:
    allowed_n = random.randint(2, len(REGIONS))
    allowed = random.sample(REGIONS, allowed_n)
    source = random.choice(allowed)
    deadline_h = random.randint(2, 36)
    return {
        "job_id": f"lb-{uuid.uuid4().hex[:12]}",
        "deadline": (datetime.now(timezone.utc) + timedelta(hours=deadline_h)).isoformat(),
        "compute": {
            "cpu": random.choice([2, 4, 8, 16]),
            "memory_gb": random.choice([4, 8, 16, 32]),
            "gpu": random.choice(GPUS),
        },
        "estimated_kwh": round(random.uniform(0.5, 12.0), 3),
        "data_size_gb": round(random.uniform(0.0, 50.0), 2),
        "source_region": source,
        "allowed_regions": allowed,
        "priority": random.choice(PRIORITIES),
        "team": random.choice(TEAMS),
        "mode": random.choice(MODES),
    }


# --- shared sim state -------------------------------------------------------


@dataclass
class SimState:
    started_at: float = field(default_factory=time.monotonic)
    sent: int = 0
    accepted: int = 0
    refused: int = 0
    failed: int = 0
    in_flight: int = 0
    region_decisions: dict[str, int] = field(default_factory=dict)
    naive_g_total: float = 0.0
    actual_g_total: float = 0.0
    saved_g_total: float = 0.0
    latencies_ms: deque[float] = field(default_factory=lambda: deque(maxlen=200))
    recent_events: deque[str] = field(default_factory=lambda: deque(maxlen=8))
    api_load: dict | None = None
    api_unreachable: bool = False


def _record_decision(state: SimState, decision: dict, latency_ms: float) -> None:
    state.latencies_ms.append(latency_ms)
    region = decision.get("region")
    if region is None:
        state.refused += 1
        state.recent_events.appendleft(
            f"refused  team={decision.get('explanation','?')[:40]} "
        )
        return
    state.accepted += 1
    state.region_decisions[region] = state.region_decisions.get(region, 0) + 1
    naive = float(decision.get("naive_estimate_g") or 0.0)
    actual = float((decision.get("components") or {}).get("total_carbon_g") or 0.0)
    saved = float(decision.get("honest_savings_g") or 0.0)
    state.naive_g_total += naive
    state.actual_g_total += actual
    state.saved_g_total += saved
    flag = " neg-price" if decision.get("curtailment_active") else ""
    state.recent_events.appendleft(
        f"{decision.get('job_id','')[:14]:<14} -> {region:<3} "
        f"{actual:7.1f}g  saved {saved:6.1f}g{flag}"
    )


# --- workers ----------------------------------------------------------------


async def _submit(client: httpx.AsyncClient, api: str, job: dict, state: SimState) -> None:
    state.sent += 1
    state.in_flight += 1
    t0 = time.perf_counter()
    try:
        resp = await client.post(f"{api}/jobs", json=job, timeout=30.0)
        if resp.status_code >= 400:
            # 503 from orchestrator — treat as failure not refusal
            state.failed += 1
            state.recent_events.appendleft(
                f"HTTP {resp.status_code} {job['job_id'][:14]}"
            )
            return
        decision = resp.json()
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        _record_decision(state, decision, elapsed_ms)
    except Exception as exc:
        state.failed += 1
        state.recent_events.appendleft(f"error {type(exc).__name__}: {str(exc)[:50]}")
    finally:
        state.in_flight -= 1


async def _producer(
    api: str,
    base_rps: float,
    pattern: str,
    duration: float,
    workers: int,
    state: SimState,
) -> None:
    """Generate Poisson arrivals shaped by ``pattern``, fan out to ``workers``."""
    deadline = state.started_at + duration
    sem = asyncio.Semaphore(workers)
    timeout = httpx.Timeout(connect=5.0, read=30.0, write=5.0, pool=5.0)

    async with httpx.AsyncClient(timeout=timeout) as client:
        async def _one(job: dict) -> None:
            async with sem:
                await _submit(client, api, job, state)

        background: list[asyncio.Task] = []
        while time.monotonic() < deadline:
            t = time.monotonic() - state.started_at
            rps = _arrival_rate(pattern, base_rps, t)
            await asyncio.sleep(_next_interval(rps))
            job = _synth_job()
            background.append(asyncio.create_task(_one(job)))
            background = [t for t in background if not t.done()]

        if background:
            await asyncio.gather(*background, return_exceptions=True)


async def _load_poller(api: str, state: SimState) -> None:
    """Poll /load every 500ms so the dashboard tracks API-side state."""
    timeout = httpx.Timeout(connect=2.0, read=2.0, write=2.0, pool=2.0)
    async with httpx.AsyncClient(timeout=timeout) as client:
        while True:
            try:
                resp = await client.get(f"{api}/load")
                if resp.status_code == 200:
                    state.api_load = resp.json()
                    state.api_unreachable = False
                else:
                    state.api_unreachable = True
            except Exception:
                state.api_unreachable = True
            await asyncio.sleep(0.5)


# --- dashboard --------------------------------------------------------------


def _bar(util: float, width: int = 20) -> str:
    util = max(0.0, min(1.0, util))
    filled = int(util * width)
    if util > 0.85:
        color = f"{CSI}31m"  # red
    elif util > 0.6:
        color = f"{CSI}33m"  # yellow
    else:
        color = f"{CSI}32m"  # green
    return f"{color}{'█' * filled}{CSI}0m{'·' * (width - filled)}"


def _percentile(samples: list[float], pct: float) -> float:
    if not samples:
        return 0.0
    s = sorted(samples)
    k = int(round((pct / 100.0) * (len(s) - 1)))
    return s[k]


def _render(state: SimState, base_rps: float, pattern: str, duration: float) -> str:
    elapsed = time.monotonic() - state.started_at
    instantaneous_rps = _arrival_rate(pattern, base_rps, elapsed)
    realized_rps = state.sent / elapsed if elapsed > 0 else 0.0
    lat = list(state.latencies_ms)
    p50 = _percentile(lat, 50)
    p95 = _percentile(lat, 95)

    out: list[str] = []
    out.append(f"{HOME}{CSI}1m GreenShift Load Balancer Simulator {CSI}0m"
               f"   pattern={pattern}  base={base_rps:.1f} rps"
               f"   target={instantaneous_rps:.2f} rps   "
               f"elapsed={elapsed:6.1f}s / {duration:.0f}s")
    out.append("")

    if state.api_unreachable:
        out.append(f"{CSI}31m ! backend at /load is unreachable — is uvicorn running?{CSI}0m")
        out.append("")

    out.append(f"  sent={state.sent:<5}  in-flight={state.in_flight:<3}  "
               f"accepted={state.accepted:<5}  refused={state.refused:<3}  "
               f"failed={state.failed:<3}  realized={realized_rps:5.2f} rps")
    out.append(f"  p50 latency={p50:6.1f} ms   p95 latency={p95:6.1f} ms")
    out.append("")

    out.append(f"{CSI}1m Per-region server fleet (live from /load){CSI}0m")
    out.append(
        f"  {'region':<6}{'active/cap':<13}{'utilization':<24}"
        f"{'p50/p95 ms':<14}{'ok':>5} {'err':>4} {'rej':>4}"
    )
    if state.api_load and state.api_load.get("regions"):
        for r in state.api_load["regions"]:
            cap = r["capacity"]
            active = r["active"]
            util = r["utilization"]
            p50 = r.get("p50_latency_ms", 0.0)
            p95 = r.get("p95_latency_ms", 0.0)
            ok = r.get("total_completed", 0)
            err = r.get("total_failed", 0)
            rej = r.get("total_rejected", 0)
            out.append(
                f"  {r['region']:<6}{f'{active:>3}/{cap:<3}':<13}"
                f"{_bar(util)} {util*100:5.1f}%   "
                f"{p50:5.0f}/{p95:<5.0f}  {ok:>5} {err:>4} {rej:>4}"
            )
        fleet = state.api_load.get("fleet_utilization", 0.0)
        out.append(f"  {'fleet':<6}{'':<13}{_bar(fleet)} {fleet*100:5.1f}%")
    else:
        out.append("  (waiting for /load …)")
    out.append("")

    out.append(f"{CSI}1m Decisions by region (this session){CSI}0m")
    if state.region_decisions:
        total = sum(state.region_decisions.values())
        for region, n in sorted(
            state.region_decisions.items(), key=lambda kv: -kv[1]
        ):
            share = n / total if total else 0.0
            out.append(f"  {region:<4}{n:>5}  {_bar(share)}  {share*100:5.1f}%")
    else:
        out.append("  no decisions yet")
    out.append("")

    out.append(f"{CSI}1m Carbon ledger{CSI}0m")
    if state.naive_g_total > 0:
        savings_pct = 100.0 * (state.naive_g_total - state.actual_g_total) / state.naive_g_total
    else:
        savings_pct = 0.0
    out.append(f"  naive  total: {state.naive_g_total:>11.1f} g")
    out.append(f"  actual total: {state.actual_g_total:>11.1f} g")
    out.append(f"  saved        : {state.saved_g_total:>11.1f} g  ({savings_pct:5.1f}%)")
    out.append("")

    out.append(f"{CSI}1m Recent decisions{CSI}0m")
    for line in state.recent_events:
        out.append(f"  {line}")

    out.append(f"{CSI}0J")  # clear to end of screen
    return "\n".join(out)


async def _renderer(state: SimState, base_rps: float, pattern: str, duration: float) -> None:
    sys.stdout.write(CLEAR + HIDE)
    sys.stdout.flush()
    try:
        while True:
            sys.stdout.write(_render(state, base_rps, pattern, duration))
            sys.stdout.flush()
            await asyncio.sleep(0.25)
    finally:
        sys.stdout.write(SHOW + "\n")
        sys.stdout.flush()


# --- entrypoint -------------------------------------------------------------


async def _amain(args: argparse.Namespace) -> int:
    random.seed(args.seed)
    state = SimState()

    producer = asyncio.create_task(
        _producer(args.api, args.rps, args.pattern, args.duration, args.workers, state)
    )
    poller = asyncio.create_task(_load_poller(args.api, state))
    renderer = asyncio.create_task(_renderer(state, args.rps, args.pattern, args.duration))

    try:
        await producer
    finally:
        # graceful shutdown
        poller.cancel()
        renderer.cancel()
        for t in (poller, renderer):
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass

    # final summary printed below the dashboard
    elapsed = time.monotonic() - state.started_at
    print()
    print(f"== summary ({elapsed:.1f}s) ==")
    print(f"sent={state.sent}  accepted={state.accepted}  refused={state.refused}  failed={state.failed}")
    if state.region_decisions:
        dist = ", ".join(f"{r}={n}" for r, n in sorted(state.region_decisions.items()))
        print(f"region distribution: {dist}")
    if state.naive_g_total > 0:
        savings_pct = 100.0 * (state.naive_g_total - state.actual_g_total) / state.naive_g_total
        print(f"carbon: naive={state.naive_g_total:.1f}g  actual={state.actual_g_total:.1f}g  "
              f"saved={state.saved_g_total:.1f}g  ({savings_pct:.1f}%)")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description="GreenShift load balancer simulator")
    p.add_argument("--api", default=DEFAULT_API, help="backend base URL")
    p.add_argument("--rps", type=float, default=3.0, help="baseline arrivals per second")
    p.add_argument("--workers", type=int, default=16, help="max in-flight requests")
    p.add_argument("--duration", type=float, default=60.0, help="seconds to run")
    p.add_argument("--pattern", choices=["steady", "wave", "burst"], default="wave")
    p.add_argument("--seed", type=int, default=int(time.time()), help="RNG seed")
    args = p.parse_args()

    try:
        return asyncio.run(_amain(args))
    except KeyboardInterrupt:
        sys.stdout.write(SHOW + "\n")
        print("interrupted")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
