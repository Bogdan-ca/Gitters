"""Wipe `decisions` + `budget_ledger` and seed a fresh batch of paired jobs.

Useful after changing the carbon math: historical pairs are still scored under
the old optimizer, so the dashboard's saved-pct stays inflated until they roll
out of the rolling window. Running this script drops the old rows and replays
the simulator pipeline in-process — no HTTP server, no LLM calls — so a fresh
batch is on disk in a few seconds and the dashboard reflects current math
immediately.

Usage (from repo root):

    python scripts/seed_decisions.py             # 200 paired jobs (default)
    python scripts/seed_decisions.py --pairs 500 # custom batch size
    python scripts/seed_decisions.py --keep      # skip the truncate step
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Mirror api/main.py: silence noisy adapter warnings during the seed.
# Every adapter silent-skips on failure, so the WARNING-per-region output
# is not actionable — bump the parent logger to ERROR by default.
logging.getLogger("greenshift.adapter").setLevel(
    os.getenv("GREENSHIFT_ADAPTER_LOG_LEVEL", "ERROR").upper()
)

from api import orchestrator, simulator
from api.db.connection import connect, init_db
from api.zones import zone_of


async def _truncate() -> tuple[int, int]:
    async with connect() as conn:
        cur = await conn.execute("SELECT COUNT(*) FROM decisions")
        (decisions_n,) = await cur.fetchone()
        cur = await conn.execute("SELECT COUNT(*) FROM budget_ledger")
        (ledger_n,) = await cur.fetchone()
        await conn.execute("DELETE FROM decisions")
        await conn.execute("DELETE FROM budget_ledger")
        await conn.commit()
    return decisions_n, ledger_n


async def _seed(pairs: int) -> dict[str, float]:
    """Replay `simulator._run_one_pair` ``pairs`` times. Returns a quick summary."""
    base_total = 0.0
    gs_total = 0.0
    base_overhead = 0.0
    gs_overhead = 0.0
    by_zone: dict[str, dict[str, float]] = defaultdict(
        lambda: {"pairs": 0, "base_g": 0.0, "gs_g": 0.0, "base_oh": 0.0, "gs_oh": 0.0}
    )
    completed = 0
    for i in range(pairs):
        # Build matched manifests the same way the live simulator does, but
        # call orchestrator.run directly so we don't need a running uvicorn.
        base_id = f"seed-{i:05d}"
        baseline_job = simulator._synth_job(base_id, mode="baseline")
        greenshift_job = simulator._synth_job(base_id, mode="honest")
        greenshift_job = greenshift_job.model_copy(update={
            "deadline": baseline_job.deadline,
            "compute": baseline_job.compute,
            "estimated_kwh": baseline_job.estimated_kwh,
            "data_size_gb": baseline_job.data_size_gb,
            "source_region": baseline_job.source_region,
            "allowed_regions": baseline_job.allowed_regions,
            "priority": baseline_job.priority,
            "team": baseline_job.team,
        })

        try:
            base_dec = await orchestrator.run(baseline_job)
            gs_dec = await orchestrator.run(greenshift_job)
        except Exception as exc:  # noqa: BLE001
            print(f"  ! pair {i} failed: {type(exc).__name__}: {exc}", file=sys.stderr)
            continue

        completed += 1
        b_g = base_dec.components.total_carbon_g
        g_g = gs_dec.components.total_carbon_g
        b_oh = base_dec.overhead.total_co2_g if base_dec.overhead else 0.0
        g_oh = gs_dec.overhead.total_co2_g if gs_dec.overhead else 0.0
        base_total += b_g
        gs_total += g_g
        base_overhead += b_oh
        gs_overhead += g_oh

        zone = zone_of(base_dec.region)
        z = by_zone[zone]
        z["pairs"] += 1
        z["base_g"] += b_g
        z["gs_g"] += g_g
        z["base_oh"] += b_oh
        z["gs_oh"] += g_oh

        if (i + 1) % 25 == 0:
            print(f"  {i + 1}/{pairs} pairs seeded …")

    saved = base_total - gs_total
    saved_pct = (saved / base_total * 100.0) if base_total else 0.0
    overhead_delta = gs_overhead - base_overhead
    net_saved = saved - overhead_delta

    return {
        "completed_pairs": completed,
        "base_total_g": base_total,
        "gs_total_g": gs_total,
        "saved_g": saved,
        "saved_pct": saved_pct,
        "base_overhead_g": base_overhead,
        "gs_overhead_g": gs_overhead,
        "overhead_delta_g": overhead_delta,
        "overhead_per_job_g": overhead_delta / completed if completed else 0.0,
        "net_saved_g": net_saved,
        "net_saved_pct": (net_saved / base_total * 100.0) if base_total else 0.0,
        "by_zone": by_zone,
    }


def _print_summary(s: dict) -> None:
    n = s["completed_pairs"]
    print()
    print(f"=== Seed summary · {n} pairs ===")
    print(f"  baseline total  : {s['base_total_g']:>12,.1f} g")
    print(f"  greenshift total: {s['gs_total_g']:>12,.1f} g")
    print(f"  gross saved     : {s['saved_g']:>12,.1f} g  ({s['saved_pct']:.1f}%)")
    print()
    print("  --- the bad side: overhead of switching ---")
    print(f"  baseline LB overhead  : {s['base_overhead_g']:>10,.4f} g  (constant-time route)")
    print(f"  greenshift overhead   : {s['gs_overhead_g']:>10,.4f} g  (slot enum + adapters + scoring)")
    print(f"  delta (extra burned)  : {s['overhead_delta_g']:>10,.4f} g  total")
    print(f"  delta per job         : {s['overhead_per_job_g']*1000:>10,.2f} mg / job")
    print()
    print(f"  net saved (gross - overhead delta): {s['net_saved_g']:,.1f} g ({s['net_saved_pct']:.1f}%)")
    print()
    print("  --- per-zone rollup ---")
    print(f"  {'zone':<14} {'pairs':>6} {'base g':>12} {'gs g':>12} {'saved %':>9} {'oh/job mg':>11}")
    by_zone = s["by_zone"]
    for zone in sorted(by_zone, key=lambda z: by_zone[z]["pairs"], reverse=True):
        z = by_zone[zone]
        z_saved_pct = ((z["base_g"] - z["gs_g"]) / z["base_g"] * 100.0) if z["base_g"] else 0.0
        z_oh_per_job = ((z["gs_oh"] - z["base_oh"]) / z["pairs"] * 1000.0) if z["pairs"] else 0.0
        print(
            f"  {zone:<14} {z['pairs']:>6} "
            f"{z['base_g']:>12,.0f} {z['gs_g']:>12,.0f} "
            f"{z_saved_pct:>8.1f}% {z_oh_per_job:>10,.2f}"
        )


async def main() -> int:
    parser = argparse.ArgumentParser(description="Seed a fresh batch of paired decisions")
    parser.add_argument("--pairs", type=int, default=200, help="number of paired jobs (default 200)")
    parser.add_argument("--keep", action="store_true", help="skip the truncate step")
    args = parser.parse_args()

    await init_db()
    if not args.keep:
        d, l = await _truncate()
        print(f"truncated decisions ({d} rows) + budget_ledger ({l} rows)")

    print(f"seeding {args.pairs} paired jobs (current optimizer math)…")
    summary = await _seed(args.pairs)
    _print_summary(summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
