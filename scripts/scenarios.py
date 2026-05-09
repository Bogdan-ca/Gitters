"""Demo scenarios (integration spec §7).

Submits a small set of canned jobs to the running backend and prints the
resulting decisions. The headline is Scenario 4 — negative-price mode — which
demonstrates the new core of the pitch: the optimizer schedules into a slot
where the wholesale market clears below zero, so execution carbon is treated
as zero (generators were paying consumers to take that kWh).

Usage (with the backend running on :8000):

    python scripts/scenarios.py             # run all four scenarios
    python scripts/scenarios.py --only 4    # just the negative-price demo
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

DEFAULT_API = "http://localhost:8000"


def _now_plus(hours: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat()


SCENARIOS = {
    1: {
        "label": "naive baseline (strawman)",
        "manifest": {
            "job_id": "scn1-naive",
            "compute": {"cpu": 4, "memory_gb": 16},
            "estimated_kwh": 5.0,
            "data_size_gb": 10.0,
            "source_region": "DE",
            "allowed_regions": ["DE", "FR", "ES"],
            "team": "acme-research",
            "mode": "naive",
        },
        "deadline_hours": 24,
    },
    2: {
        "label": "honest mode — marginal estimator + transfer / coldstart",
        "manifest": {
            "job_id": "scn2-honest",
            "compute": {"cpu": 4, "memory_gb": 16},
            "estimated_kwh": 5.0,
            "data_size_gb": 10.0,
            "source_region": "DE",
            "allowed_regions": ["DE", "FR", "ES"],
            "team": "acme-research",
            "mode": "honest",
        },
        "deadline_hours": 24,
    },
    3: {
        "label": "curtailment_only — high renewable share",
        "manifest": {
            "job_id": "scn3-curtail",
            "compute": {"cpu": 8, "memory_gb": 32, "gpu": "A100"},
            "estimated_kwh": 8.0,
            "data_size_gb": 2.0,
            "source_region": "DE",
            "allowed_regions": ["DE", "DK1", "ES", "FR"],
            "team": "acme-research",
            "mode": "curtailment_only",
        },
        "deadline_hours": 24,
    },
    4: {
        # The pitch moment. Generators in ES / FR / DE are paying consumers
        # to take midday solar, so execution carbon for this slot is zero.
        # Deadline is 36h so the optimizer can reach tomorrow's solar peak.
        "label": "negative_price — generators paying consumers (the pitch)",
        "manifest": {
            "job_id": "scn4-neg-price",
            "compute": {"cpu": 8, "memory_gb": 32, "gpu": "A100"},
            "estimated_kwh": 8.0,
            "data_size_gb": 2.0,
            "source_region": "DE",
            "allowed_regions": ["DE", "ES", "FR"],
            "priority": "low",
            "team": "acme-research",
            "mode": "negative_price",
        },
        "deadline_hours": 36,
    },
}


def _hydrate_deadline(spec: dict) -> dict:
    payload = dict(spec["manifest"])
    payload["deadline"] = _now_plus(spec["deadline_hours"])
    return payload


def submit(api: str, payload: dict) -> dict | None:
    try:
        with httpx.Client(timeout=60) as c:
            r = c.post(f"{api}/jobs", json=payload)
        r.raise_for_status()
        return r.json()
    except Exception as exc:
        print(f"  ! request failed: {exc}", file=sys.stderr)
        return None


def main() -> int:
    parser = argparse.ArgumentParser(description="GreenShift demo scenarios")
    parser.add_argument("--api", default=DEFAULT_API)
    parser.add_argument("--only", type=int, choices=list(SCENARIOS), default=None)
    args = parser.parse_args()

    targets = [args.only] if args.only else list(SCENARIOS)
    for n in targets:
        spec = SCENARIOS[n]
        payload = _hydrate_deadline(spec)
        print(f"\n[scenario {n}] {spec['label']}")
        decision = submit(args.api, payload)
        if decision is None:
            continue
        comp = decision.get("components", {}) or {}
        print(f"  region   : {decision.get('region')}")
        print(f"  start    : {decision.get('start_time')}")
        print(f"  total g  : {comp.get('total_carbon_g')}")
        print(f"  naive g  : {decision.get('naive_estimate_g')}")
        print(f"  saved g  : {decision.get('honest_savings_g')}")
        print(f"  curtail? : {decision.get('curtailment_active')}")
        print(f"  reason   : {decision.get('explanation')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
