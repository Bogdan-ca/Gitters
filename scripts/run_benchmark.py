"""Run N synthetic jobs against a running backend, dump CSV.

Each job is submitted twice — once in naive mode, once in honest mode — so the
waterfall has a clean A/B per job. Deterministic seed (42) so the demo numbers
don't drift between runs.
"""
from __future__ import annotations

import argparse
import os
import random
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

REGIONS = ["DE", "DK1", "ES", "RO", "FR"]
TEAMS = ["acme-research", "acme-platform"]
PRIORITIES = ["low", "medium", "high"]
DEFAULT_API = os.getenv("GREENSHIFT_API", "http://localhost:8000")
RESULTS_PATH = Path(__file__).resolve().parents[1] / "benchmarks" / "results.csv"


def synthesize_job(rng: random.Random) -> dict:
    allowed_n = rng.randint(2, len(REGIONS))
    allowed = rng.sample(REGIONS, allowed_n)
    source = rng.choice(allowed)
    deadline = datetime.now(timezone.utc) + timedelta(hours=rng.randint(2, 48))
    return {
        "job_id": f"bench-{uuid.UUID(int=rng.getrandbits(128))}",
        "deadline": deadline.isoformat(),
        "compute": {
            "cpu": rng.choice([2, 4, 8, 16]),
            "memory_gb": rng.choice([4, 8, 16, 32]),
            "gpu": rng.choice([None, None, "A100"]),
        },
        "estimated_kwh": round(rng.uniform(1.0, 50.0), 3),
        "data_size_gb": round(rng.uniform(0.0, 500.0), 2),
        "source_region": source,
        "allowed_regions": allowed,
        "priority": rng.choice(PRIORITIES),
        "team": rng.choice(TEAMS),
    }


def submit(client: httpx.Client, api: str, job: dict, mode: str) -> dict | None:
    payload = {**job, "mode": mode}
    try:
        resp = client.post(f"{api}/jobs", json=payload, timeout=30.0)
        resp.raise_for_status()
        return resp.json()
    except Exception as exc:
        print(f"[error] {job['job_id']} mode={mode}: {exc}", file=sys.stderr)
        return None


def to_row(job_id: str, mode: str, decision: dict) -> dict:
    components = decision.get("components") or {}
    return {
        "job_id": job_id,
        "mode": mode,
        "region": decision.get("region"),
        "execution_carbon_g": components.get("execution_carbon_g"),
        "transfer_carbon_g": components.get("transfer_carbon_g"),
        "coldstart_carbon_g": components.get("coldstart_carbon_g"),
        "total_carbon_g": components.get("total_carbon_g"),
        "naive_estimate_g": decision.get("naive_estimate_g"),
        "honest_savings_g": decision.get("honest_savings_g"),
        "curtailment_active": decision.get("curtailment_active"),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="GreenShift benchmark runner")
    parser.add_argument("--n", type=int, default=20, help="number of jobs (default 20)")
    parser.add_argument("--api", default=DEFAULT_API, help="backend base URL")
    parser.add_argument("--out", default=str(RESULTS_PATH), help="output CSV path")
    args = parser.parse_args()

    rng = random.Random(42)
    rows: list[dict] = []
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    with httpx.Client() as client:
        for i in range(args.n):
            job = synthesize_job(rng)
            for mode in ("naive", "honest"):
                decision = submit(client, args.api, job, mode)
                if decision is None:
                    continue
                rows.append(to_row(job["job_id"], mode, decision))
            if (i + 1) % 5 == 0:
                print(f"submitted {i + 1}/{args.n}")

    if not rows:
        print("no successful results — is the backend running?", file=sys.stderr)
        return 1

    df = pd.DataFrame(rows, columns=[
        "job_id", "mode", "region",
        "execution_carbon_g", "transfer_carbon_g", "coldstart_carbon_g",
        "total_carbon_g", "naive_estimate_g", "honest_savings_g",
        "curtailment_active",
    ])
    df.to_csv(out_path, index=False)

    honest = df[df["mode"] == "honest"]
    naive_for_honest = honest["naive_estimate_g"].astype(float)
    savings_pct = (
        (honest["honest_savings_g"].astype(float) / naive_for_honest.replace(0, pd.NA)) * 100.0
    ).dropna()
    avg_savings = float(savings_pct.mean()) if not savings_pct.empty else 0.0
    curtailment_count = int(honest["curtailment_active"].fillna(False).astype(bool).sum())

    print()
    print(f"jobs run            : {args.n}")
    print(f"rows written        : {len(rows)} -> {out_path}")
    print(f"avg honest savings  : {avg_savings:.1f}%")
    print(f"curtailment_active  : {curtailment_count}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
