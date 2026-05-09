"""GreenShift Streamlit dashboard.

Four tabs (Live Map, Decision Trace, Waterfall, Carbon Budget) talking to the
backend over HTTP. Base scaffold only — visuals are TODO placeholders.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import httpx
import pandas as pd
import plotly.graph_objects as go
import pydeck as pdk
import streamlit as st

API_URL = os.getenv("GREENSHIFT_API", "http://localhost:8000")
HTTP_TIMEOUT = 5.0

REGIONS: list[dict[str, Any]] = [
    {"code": "DE",  "name": "Germany",  "lat": 51.1657, "lng": 10.4515, "intensity": 380},
    {"code": "DK1", "name": "Denmark",  "lat": 56.2639, "lng": 9.5018,  "intensity": 120},
    {"code": "ES",  "name": "Spain",    "lat": 40.4637, "lng": -3.7492, "intensity": 210},
    {"code": "RO",  "name": "Romania",  "lat": 45.9432, "lng": 24.9668, "intensity": 290},
    {"code": "FR",  "name": "France",   "lat": 46.6034, "lng": 1.8883,  "intensity": 60},
]

TEAMS = ["platform", "research", "data", "ml"]

st.set_page_config(page_title="GreenShift", layout="wide")


def _client() -> httpx.Client:
    return httpx.Client(base_url=API_URL, timeout=HTTP_TIMEOUT)


def _intensity_to_rgb(intensity: float) -> list[int]:
    # red->green ramp; clamped at 500 gCO2/kWh for color saturation
    t = max(0.0, min(1.0, intensity / 500.0))
    return [int(255 * t), int(255 * (1 - t)), 60]


with st.sidebar:
    st.title("GreenShift")
    st.caption(f"API: {API_URL}")
    selected_team = st.selectbox("Team", TEAMS, index=0)

tab_map, tab_trace, tab_waterfall, tab_budget = st.tabs(
    ["Live Map", "Decision Trace", "Waterfall", "Carbon Budget"]
)


# --- Tab 1: Live Map --------------------------------------------------------
with tab_map:
    st.subheader("Carbon intensity by region")
    st.caption("Mock intensities — wire to /regions or carbon adapter.")

    map_df = pd.DataFrame(
        [
            {
                **r,
                "color": _intensity_to_rgb(r["intensity"]),
                "radius": 80_000,
            }
            for r in REGIONS
        ]
    )

    layer = pdk.Layer(
        "ScatterplotLayer",
        data=map_df,
        get_position="[lng, lat]",
        get_fill_color="color",
        get_radius="radius",
        pickable=True,
        opacity=0.7,
    )
    # TODO: curtailment heatmap pulse layer (HeatmapLayer) keyed off ENTSO-E.
    view_state = pdk.ViewState(latitude=48.5, longitude=9.0, zoom=3.2)
    st.pydeck_chart(
        pdk.Deck(
            layers=[layer],
            initial_view_state=view_state,
            tooltip={"text": "{name}\n{intensity} gCO2/kWh"},
        )
    )


# --- Tab 2: Decision Trace --------------------------------------------------
with tab_trace:
    st.subheader("Most recent decision")

    decision: dict[str, Any] | None = None
    try:
        with _client() as c:
            resp = c.get("/decisions", params={"limit": 1})
            resp.raise_for_status()
            payload = resp.json()
            if payload:
                decision = payload[0]
    except httpx.HTTPError as exc:
        st.error(f"Failed to fetch /decisions: {exc}")

    if decision is None:
        st.info("No decisions yet. POST a job to /jobs to populate this tab.")
    else:
        st.markdown(f"**Explanation:** {decision.get('explanation', '—')}")

        st.info(
            "Trace data not yet wired through API — TODO: extend Decision to "
            "include trace, or add /decisions/{job_id}/trace endpoint"
        )

        components = decision.get("components", {})
        row = {
            "region": decision.get("region"),
            "start_time": decision.get("start_time"),
            "execution_g": components.get("execution_carbon_g"),
            "transfer_g": components.get("transfer_carbon_g"),
            "coldstart_g": components.get("coldstart_carbon_g"),
            "total_g": components.get("total_carbon_g"),
            "naive_estimate_g": decision.get("naive_estimate_g"),
            "honest_savings_g": decision.get("honest_savings_g"),
            "curtailment_active": decision.get("curtailment_active"),
        }
        st.dataframe(pd.DataFrame([row]), use_container_width=True)


# --- Tab 3: Waterfall -------------------------------------------------------
with tab_waterfall:
    st.subheader("Naive vs honest carbon savings")

    benchmark_path = Path(__file__).resolve().parent.parent / "benchmarks" / "results.csv"

    labels = [
        "naive_avg",
        "minus_marginal",
        "minus_transfer",
        "minus_coldstart",
        "curtailment_only",
    ]

    if benchmark_path.exists():
        bench = pd.read_csv(benchmark_path)
        # TODO: aggregate bench rows into the 5 waterfall buckets.
        values = [1000, -180, -40, -25, -120]
    else:
        st.warning("Run scripts/run_benchmark.py first")
        values = [1000, -180, -40, -25, -120]

    fig = go.Figure(
        go.Waterfall(
            name="carbon",
            orientation="v",
            measure=["absolute", "relative", "relative", "relative", "total"],
            x=labels,
            y=values,
            connector={"line": {"color": "rgb(120,120,120)"}},
        )
    )
    fig.update_layout(title="gCO2 per job", showlegend=False)
    st.plotly_chart(fig, use_container_width=True)


# --- Tab 4: Carbon Budget ---------------------------------------------------
with tab_budget:
    st.subheader(f"Budget — {selected_team}")

    budget: dict[str, Any] | None = None
    try:
        with _client() as c:
            resp = c.get(f"/budgets/{selected_team}")
            resp.raise_for_status()
            budget = resp.json()
    except httpx.HTTPError as exc:
        st.error(f"Failed to fetch /budgets/{selected_team}: {exc}")

    if budget is not None:
        col_a, col_b, col_c, col_d = st.columns(4)
        col_a.metric("Allocated (g)", f"{budget.get('allocated_g', 0):,.0f}")
        col_b.metric("Consumed (g)", f"{budget.get('consumed_g', 0):,.0f}")
        col_c.metric("Remaining (g)", f"{budget.get('remaining_g', 0):,.0f}")
        overrun = budget.get("projected_overrun_pct", 0.0)
        col_d.metric("Projected overrun", f"{overrun:.1f}%")

        if overrun > 0:
            try:
                with _client() as c:
                    resp = c.get(
                        "/decisions",
                        params={"team": selected_team, "limit": 10},
                    )
                    resp.raise_for_status()
                    recent = resp.json()
            except httpx.HTTPError as exc:
                st.error(f"Failed to fetch refusal history: {exc}")
                recent = []

            refusals = [d for d in recent if d.get("region") is None]
            if refusals:
                st.warning("Most recent refusal")
                st.write(refusals[0].get("explanation", "—"))
