"""Math-correctness tests for the audit-tab waterfalls.

These guard ``dashboard/_audit_math.py``. The two functions under test power
the per-pair and aggregated-bench waterfalls in the dashboard's Audit tab —
both have been silently wrong before (the per-pair version was off by
``2 * overhead_delta``), so we lock the algebra here.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dashboard._audit_math import (  # noqa: E402
    bench_waterfall_buckets,
    pair_waterfall_buckets,
)


# ===========================================================================
# Per-pair waterfall
# ===========================================================================

class TestPairWaterfall:
    """``pair_waterfall_buckets`` — one row from /simulation/pairs."""

    def test_typical_savings_sum_closes(self):
        # A real-shape pair (NO2 -> SE3 from the live demo).
        pair = {
            "baseline_g": 609.586, "greenshift_g": 179.29,
            "baseline_overhead_g": 0.0001, "greenshift_overhead_g": 0.0086,
            "saved_g": 430.296,
        }
        b = pair_waterfall_buckets(pair)
        base_total, drop, overhead_bar, gs_total = b["values"]
        # The Plotly waterfall is [absolute, relative, relative, total] —
        # the running sum of the first three must match the final total bar.
        assert pytest.approx(base_total + drop + overhead_bar, abs=1e-9) == gs_total

    def test_regression_pair_sum_still_closes(self):
        # GreenShift picked a worse region (negative saved_g). The math
        # must close in this direction too — region-shift bar is positive.
        pair = {"baseline_g": 100.0, "greenshift_g": 130.0,
                "baseline_overhead_g": 0.0, "greenshift_overhead_g": 0.05,
                "saved_g": -30.0}
        b = pair_waterfall_buckets(pair)
        base_total, drop, overhead_bar, gs_total = b["values"]
        assert pytest.approx(base_total + drop + overhead_bar, abs=1e-9) == gs_total
        assert drop > 0, "regression case should push the region-shift bar up"

    def test_overhead_can_dominate_savings(self):
        # Tiny region win, fat compute overhead — net savings goes negative.
        pair = {"baseline_g": 100.0, "greenshift_g": 99.0,
                "baseline_overhead_g": 0.0, "greenshift_overhead_g": 5.0,
                "saved_g": 1.0}
        info = pair_waterfall_buckets(pair)["info"]
        assert info["saved_job"] == 1.0
        assert info["overhead_delta"] == 5.0
        assert info["net_saved_g"] == -4.0

    def test_zero_overhead_collapses_to_naive_minus_savings(self):
        # When both pipelines have zero overhead the math reduces to
        # naive - saved == greenshift. Useful sanity case.
        pair = {"baseline_g": 500.0, "greenshift_g": 120.0,
                "baseline_overhead_g": 0.0, "greenshift_overhead_g": 0.0,
                "saved_g": 380.0}
        b = pair_waterfall_buckets(pair)
        base_total, drop, overhead_bar, gs_total = b["values"]
        assert base_total == 500.0
        assert drop == -380.0
        assert overhead_bar == 0.0
        assert gs_total == 120.0

    def test_missing_fields_default_to_zero(self):
        # An empty dict must not crash — every field is treated as 0.
        b = pair_waterfall_buckets({})
        assert b["values"] == [0.0, 0.0, 0.0, 0.0]
        assert b["info"]["base_total"] == 0.0
        assert b["info"]["gs_total"] == 0.0

    def test_none_values_are_treated_as_zero(self):
        # /simulation/pairs sometimes omits overheads on legacy rows.
        pair = {"baseline_g": 50.0, "greenshift_g": 30.0,
                "baseline_overhead_g": None, "greenshift_overhead_g": None,
                "saved_g": 20.0}
        b = pair_waterfall_buckets(pair)
        base_total, drop, overhead_bar, gs_total = b["values"]
        assert pytest.approx(base_total + drop + overhead_bar, abs=1e-9) == gs_total
        assert overhead_bar == 0.0

    def test_shape_contract_holds(self):
        # Plotly demands four labels / measures / values, in that order.
        b = pair_waterfall_buckets({"baseline_g": 1, "greenshift_g": 1})
        assert len(b["labels"]) == 4
        assert len(b["measures"]) == 4
        assert len(b["values"]) == 4
        assert b["measures"] == ["absolute", "relative", "relative", "total"]


# ===========================================================================
# Aggregated bench waterfall
# ===========================================================================

@pytest.fixture
def bench_csv_two_jobs(tmp_path: Path) -> Path:
    """Two jobs: one curtailment, one not. Both have naive + honest rows."""
    p = tmp_path / "results.csv"
    p.write_text(
        "job_id,mode,region,total_carbon_g,naive_estimate_g,honest_savings_g,curtailment_active\n"
        "j1,naive,DE,1000,1000,0,False\n"
        "j1,honest,FR,200,1000,800,False\n"
        "j2,naive,PL,2000,2000,0,True\n"
        "j2,honest,NO2,100,2000,1900,True\n"
    )
    return p


class TestBenchWaterfall:
    """``bench_waterfall_buckets`` — aggregated view of benchmarks/results.csv."""

    def test_sum_closes_to_honest_total(self, bench_csv_two_jobs: Path):
        b = bench_waterfall_buckets(bench_csv_two_jobs)
        naive_total, drop_normal, drop_curtail, honest_total = b["values"]
        assert pytest.approx(naive_total + drop_normal + drop_curtail,
                             abs=1e-9) == honest_total

    def test_curtailment_bucket_isolates_curtailed_jobs(
        self, bench_csv_two_jobs: Path
    ):
        info = bench_waterfall_buckets(bench_csv_two_jobs)["info"]
        # j2 had curtailment: naive 2000 - honest 100 = 1900 g saved.
        assert info["saved_curtail"] == 1900.0
        # j1 had no curtailment: naive 1000 - honest 200 = 800 g saved.
        assert info["saved_normal"] == 800.0
        assert info["saved_total"] == 2700.0
        assert info["job_count"] == 2

    def test_no_curtailment_anywhere(self, tmp_path: Path):
        csv = tmp_path / "no_curtail.csv"
        csv.write_text(
            "job_id,mode,region,total_carbon_g,naive_estimate_g,honest_savings_g,curtailment_active\n"
            "j1,naive,DE,500,500,0,False\n"
            "j1,honest,NO2,100,500,400,False\n"
        )
        info = bench_waterfall_buckets(csv)["info"]
        assert info["saved_curtail"] == 0.0
        assert info["saved_normal"] == 400.0

    def test_curtailment_active_is_truthy_in_multiple_serialisations(
        self, tmp_path: Path
    ):
        # Real CSVs come from different writers — pandas booleans get
        # serialised as "True", "true" or "1". All three must count.
        csv = tmp_path / "mixed.csv"
        csv.write_text(
            "job_id,mode,region,total_carbon_g,naive_estimate_g,honest_savings_g,curtailment_active\n"
            "j1,naive,DE,1000,1000,0,True\n"
            "j1,honest,NO2,100,1000,900,true\n"
            "j2,naive,DE,500,500,0,1\n"
            "j2,honest,NO2,50,500,450,1\n"
        )
        info = bench_waterfall_buckets(csv)["info"]
        # 900 + 450 = 1350 g all curtailment, 0 g normal.
        assert info["saved_curtail"] == 1350.0
        assert info["saved_normal"] == 0.0

    def test_zero_savings_pair_does_not_break(self, tmp_path: Path):
        # When honest equals naive (no win) all buckets are zero.
        csv = tmp_path / "tie.csv"
        csv.write_text(
            "job_id,mode,region,total_carbon_g,naive_estimate_g,honest_savings_g,curtailment_active\n"
            "j1,naive,DE,500,500,0,False\n"
            "j1,honest,DE,500,500,0,False\n"
        )
        b = bench_waterfall_buckets(csv)
        info = b["info"]
        assert info["saved_total"] == 0.0
        assert info["saved_normal"] == 0.0
        assert info["saved_curtail"] == 0.0
        # Sum still closes — naive 500 + 0 + 0 == honest 500.
        assert pytest.approx(sum(b["values"][:3]), abs=1e-9) == b["values"][3]

    def test_shape_contract_holds(self, bench_csv_two_jobs: Path):
        b = bench_waterfall_buckets(bench_csv_two_jobs)
        assert len(b["labels"]) == 4
        assert len(b["measures"]) == 4
        assert len(b["values"]) == 4
        assert b["measures"] == ["absolute", "relative", "relative", "total"]
