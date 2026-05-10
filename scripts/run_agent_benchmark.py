"""Honest harness — agent vs deterministic optimizer.

Runs each scenario through ``POST /agent/plan`` and prints a leaderboard
showing total gCO2 for both lanes. The endpoint scores both with the same
``optimizer.score_slot``, so any difference comes from policy, not from
diverging input data.

Multi-job batches are where the agent can plausibly win: the deterministic
optimizer scores each job independently, but a planner that sees every job
at once can spread them across regions or pick slots a per-job view would
miss.

Usage (with backend on :8000):

    python scripts/run_agent_benchmark.py
    python scripts/run_agent_benchmark.py --scenario solo_clean
    python scripts/run_agent_benchmark.py --no-save           # don't write JSON
    python scripts/run_agent_benchmark.py --include-trace     # save full transcripts

Output lands in ``benchmarks/agent/<UTC ISO>.json`` for the dashboard.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

DEFAULT_API = "http://localhost:8000"
OUTPUT_DIR = Path(__file__).resolve().parents[1] / "benchmarks" / "agent"


def _hours(h: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=h)).isoformat()


def _job(
    job_id: str,
    *,
    kwh: float,
    data_gb: float,
    source: str,
    allowed: list[str],
    deadline_h: int,
    team: str = "acme-research",
    priority: str = "medium",
    gpu: str | None = None,
) -> dict[str, Any]:
    return {
        "job_id": job_id,
        "deadline": _hours(deadline_h),
        "compute": {"cpu": 8, "memory_gb": 32, "gpu": gpu},
        "estimated_kwh": kwh,
        "data_size_gb": data_gb,
        "source_region": source,
        "allowed_regions": allowed,
        "priority": priority,
        "team": team,
        "mode": "honest",
    }


# Scenarios are designed around two questions:
#  - Solo: does the agent at least replicate the optimizer for a single job?
#  - Batch: can the agent spot a multi-job plan the per-job optimizer misses?
SCENARIOS: dict[str, list[dict[str, Any]]] = {
    "solo_clean": [
        _job(
            "solo-clean-1",
            kwh=5.0, data_gb=10.0,
            source="DE", allowed=["DE", "FR", "ES"],
            deadline_h=24,
        ),
    ],
    "batch_iberia_3": [
        # Three jobs sharing the same Iberian + FR cluster. The optimizer
        # picks each one's local minimum independently; an agent should
        # notice if all three target the same hour-region and spread them.
        _job("iberia-a", kwh=4.0, data_gb=5.0, source="FR", allowed=["FR", "ES", "PT"], deadline_h=18),
        _job("iberia-b", kwh=6.0, data_gb=15.0, source="ES", allowed=["FR", "ES", "PT"], deadline_h=24),
        _job("iberia-c", kwh=3.0, data_gb=2.0, source="PT", allowed=["FR", "ES", "PT"], deadline_h=12),
    ],
    "batch_mixed_deadline_5": [
        # Mixed deadlines — short-deadline jobs are stuck in the next few
        # hours; long-deadline jobs can chase tomorrow's solar peak.
        _job("mix-tight-1", kwh=2.0, data_gb=1.0, source="DE", allowed=["DE", "NL", "BE"], deadline_h=4, priority="high"),
        _job("mix-tight-2", kwh=2.5, data_gb=2.0, source="NL", allowed=["DE", "NL", "BE"], deadline_h=6, priority="high"),
        _job("mix-loose-1", kwh=8.0, data_gb=20.0, source="DE", allowed=["DE", "ES", "FR"], deadline_h=36, gpu="A100"),
        _job("mix-loose-2", kwh=6.0, data_gb=8.0, source="FR", allowed=["FR", "ES", "PT"], deadline_h=30),
        _job("mix-loose-3", kwh=4.0, data_gb=4.0, source="DE", allowed=["DE", "DK1", "SE3"], deadline_h=24),
    ],
    "batch_negative_price_2": [
        # Both jobs are flexible enough to chase a negative-price window.
        _job("neg-1", kwh=8.0, data_gb=2.0, source="DE", allowed=["DE", "ES", "FR"], deadline_h=36, priority="low", gpu="A100"),
        _job("neg-2", kwh=5.0, data_gb=2.0, source="DE", allowed=["DE", "ES", "FR"], deadline_h=36, priority="low"),
    ],
}


def _post_plan(api: str, jobs: list[dict[str, Any]], include_trace: bool) -> dict[str, Any] | None:
    try:
        with httpx.Client(timeout=300) as c:  # planner can use up to 8 LLM turns
            r = c.post(
                f"{api}/agent/plan",
                params={"include_trace": "true" if include_trace else "false"},
                json={"jobs": jobs},
            )
        r.raise_for_status()
        return r.json()
    except httpx.HTTPStatusError as exc:
        print(f"  ! HTTP {exc.response.status_code}: {exc.response.text[:300]}", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001
        print(f"  ! request failed: {exc}", file=sys.stderr)
    return None


def _print_lane(label: str, lane: dict[str, Any]) -> None:
    print(f"  {label:<10} total={lane.get('total_g'):>8.1f} g  naive={lane.get('naive_total_g'):>8.1f} g")
    for entry in lane.get("per_job", []):
        if "error" in entry:
            print(f"      {entry.get('job_id'):<24}  ERROR: {entry['error']}")
            continue
        print(
            f"      {entry.get('job_id'):<24}  {entry.get('region'):<7}"
            f"  {entry.get('start_time')}  total={entry.get('total_g'):>7.1f} g"
        )
    if lane.get("unassigned"):
        print(f"      unassigned: {lane['unassigned']}")
    if lane.get("errors"):
        for err in lane["errors"]:
            print(f"      ! {err}")


def run_scenario(api: str, name: str, jobs: list[dict[str, Any]], include_trace: bool) -> dict[str, Any] | None:
    print(f"\n=== {name} ({len(jobs)} job{'s' if len(jobs) != 1 else ''}) ===")
    response = _post_plan(api, jobs, include_trace)
    if response is None:
        return None

    print(
        f"  world: {len(response['world']['regions'])} regions, "
        f"{response['world']['slots']} slots, "
        f"hydrate={response['world']['hydrate_ms']:.0f} ms"
    )
    _print_lane("optimizer", response["optimizer"])
    _print_lane("agent", response["agent"])

    agent = response["agent"]
    print(
        f"  agent: status={agent['status']}  iterations={agent['iterations']}"
        f"  provider={agent['provider']}"
    )
    if agent.get("rationale"):
        print(f"  rationale: {agent['rationale']}")

    cmp = response["comparison"]
    print(
        f"  >> winner: {cmp['winner']}  "
        f"savings_g={cmp['savings_g']:+.1f}  savings_pct={cmp['savings_pct']:+.2f}%"
    )
    return response


def main() -> int:
    parser = argparse.ArgumentParser(description="GreenShift agent vs optimizer harness")
    parser.add_argument("--api", default=DEFAULT_API)
    parser.add_argument("--scenario", choices=list(SCENARIOS) + ["all"], default="all")
    parser.add_argument("--no-save", action="store_true", help="Don't write benchmarks/agent/ output")
    parser.add_argument("--include-trace", action="store_true", help="Save the full agent transcript")
    args = parser.parse_args()

    targets = list(SCENARIOS) if args.scenario == "all" else [args.scenario]

    runs: dict[str, Any] = {}
    leaderboard: list[tuple[str, dict[str, Any]]] = []
    for name in targets:
        result = run_scenario(args.api, name, SCENARIOS[name], args.include_trace)
        if result is None:
            continue
        runs[name] = result
        leaderboard.append((name, result["comparison"]))

    if leaderboard:
        print("\n=== leaderboard ===")
        wins_agent = sum(1 for _, c in leaderboard if c["winner"] == "agent")
        ties = sum(1 for _, c in leaderboard if c["winner"] == "tie")
        for name, cmp in leaderboard:
            print(f"  {name:<28} winner={cmp['winner']:<10} savings={cmp['savings_g']:+.1f} g ({cmp['savings_pct']:+.2f}%)")
        print(f"  -- agent wins: {wins_agent}/{len(leaderboard)}, ties: {ties} --")

    if not args.no_save and runs:
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        out = OUTPUT_DIR / f"{stamp}.json"
        out.write_text(json.dumps({"runs": runs, "leaderboard": dict(leaderboard)}, indent=2, default=str))
        print(f"\nsaved -> {out}")

    return 0 if runs else 1


if __name__ == "__main__":
    raise SystemExit(main())
