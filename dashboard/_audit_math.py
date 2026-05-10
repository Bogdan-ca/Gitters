"""Pure math for the audit-tab waterfalls. Streamlit-free, testable.

The dashboard imports these to build Plotly figures; pytest imports them to
verify the bucketing arithmetic doesn't regress under future edits.

Two waterfalls live in the audit tab:
  * Per-pair: ``baseline_g`` -> ``greenshift_g`` for a single simulator pair,
    accounting honestly for both pipelines' compute overhead.
  * Aggregated bench: ``benchmarks/results.csv`` summed across all jobs,
    bucketed into "region shift" vs "curtailment bonus" savings.

Both return a dict with the four ``labels / measures / values`` lists Plotly
needs, plus an ``info`` dict carrying the raw bucket totals (so callers can
render captions and tests can assert on them).
"""
from __future__ import annotations

from pathlib import Path

import pandas as pd


def pair_waterfall_buckets(pair: dict) -> dict:
    """Compute the 4-bar breakdown for a single ``/simulation/pairs`` row.

    The bars are ``[absolute, relative, relative, total]``, and the math is
    set up so that:

        base_total + (-saved_job) + overhead_delta == gs_total

    where ``base_total = baseline_g + baseline_overhead_g`` and
    ``gs_total = greenshift_g + greenshift_overhead_g``. Including overhead in
    *both* totals (rather than just one) is what makes the running sum land
    exactly on the GreenShift bar — the previous version was off by
    ``2 * overhead_delta``.
    """
    base_g = float(pair.get("baseline_g") or 0.0)
    gs_g   = float(pair.get("greenshift_g") or 0.0)
    base_overhead = float(pair.get("baseline_overhead_g") or 0.0)
    gs_overhead   = float(pair.get("greenshift_overhead_g") or 0.0)

    base_total = base_g + base_overhead
    gs_total   = gs_g + gs_overhead
    saved_job  = base_g - gs_g            # region-shift savings (job carbon)
    overhead_delta = gs_overhead - base_overhead  # extra GS compute cost

    return {
        "labels":   ["Naive total", "Region shift",
                     "Compute overhead", "GreenShift total"],
        "measures": ["absolute", "relative", "relative", "total"],
        "values":   [base_total, -saved_job, overhead_delta, gs_total],
        "info": {
            "base_total": base_total,
            "gs_total":   gs_total,
            "saved_job":  saved_job,
            "overhead_delta": overhead_delta,
            "saved_g":     float(pair.get("saved_g") or 0.0),
            "net_saved_g": saved_job - overhead_delta,
        },
    }


def bench_waterfall_buckets(csv_path: Path) -> dict:
    """Aggregate ``benchmarks/results.csv`` into the 4-bar bench waterfall.

    The CSV has one row per (job, mode) pair where ``mode`` is ``naive`` or
    ``honest``. We sum totals per mode, then split honest savings into two
    buckets: jobs that GreenShift caught during a curtailment moment vs the
    rest. The math closes such that:

        naive_total + (-saved_normal) + (-saved_curtail) == honest_total
    """
    df = pd.read_csv(csv_path)
    naive  = df[df["mode"] == "naive"]
    honest = df[df["mode"] == "honest"]
    job_count = honest["job_id"].nunique()

    naive_total  = float(naive["total_carbon_g"].sum())
    honest_total = float(honest["total_carbon_g"].sum())
    saved_total  = naive_total - honest_total

    # CSV writers serialise the curtailment_active boolean inconsistently,
    # so accept "True"/"true"/"1" all as truthy.
    curtail_jobs = honest[
        honest["curtailment_active"].astype(str).str.lower().isin(["true", "1"])
    ]
    saved_curtail = float(
        naive[naive["job_id"].isin(curtail_jobs["job_id"])]["total_carbon_g"].sum()
        - curtail_jobs["total_carbon_g"].sum()
    )
    saved_normal = max(0.0, saved_total - saved_curtail)

    return {
        "labels":   ["Naive baseline", "Region shift",
                     "Curtailment bonus", "GreenShift"],
        "measures": ["absolute", "relative", "relative", "total"],
        "values":   [naive_total, -saved_normal, -saved_curtail, honest_total],
        "info": {
            "job_count":     job_count,
            "naive_total":   naive_total,
            "honest_total":  honest_total,
            "saved_total":   saved_total,
            "saved_curtail": saved_curtail,
            "saved_normal":  saved_normal,
        },
    }
