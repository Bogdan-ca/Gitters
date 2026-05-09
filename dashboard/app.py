"""GreenShift control-room dashboard.

A mission-control / grid-operator interface over the FastAPI backend. The
left rail brands the application; the main column hosts a transcontinental
energy map (Europe + North America) backed by ``GET /live`` plus a brutalist
data-density grid surfacing every field of ``LiveRegionState``. Decision
trace, waterfall, and team budget tabs follow.

Design notes:
  - Custom CSS injected via ``st.markdown`` because Streamlit's theming
    system doesn't reach far enough for the typography and density we want.
  - Two display fonts (Bricolage Grotesque + JetBrains Mono Variable) are
    loaded from Google Fonts. Avoid swapping these — the body/numerals
    contrast is load-bearing for the visual hierarchy.
  - Map uses dark Carto basemap so the carbon-intensity scatter reads first.
  - Pulse layer fires on negative-price slots to highlight curtailment opps.
"""
from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import pandas as pd
import plotly.graph_objects as go
import pydeck as pdk
import streamlit as st

API_URL = os.getenv("GREENSHIFT_API", "http://localhost:8000")
HTTP_TIMEOUT = 8.0
TEAMS = ["platform", "research", "data", "ml"]

# Carbon-intensity color ramp (gCO2/kWh -> RGB). Tuned so the eye reads
# "very clean" as a saturated lime and "very dirty" as red, with amber in
# the middle so you can pick out moderate zones from a glance.
RAMP_STOPS: list[tuple[float, tuple[int, int, int]]] = [
    (0,    (34, 197, 94)),   # green-500
    (100,  (132, 204, 22)),  # lime-500
    (200,  (250, 204, 21)),  # yellow-400
    (350,  (249, 115, 22)),  # orange-500
    (500,  (220, 38, 38)),   # red-600
    (800,  (127, 29, 29)),   # red-900
]

# Continent presets the map switcher offers — first entry is default.
VIEW_PRESETS: dict[str, dict[str, float]] = {
    "Atlantic (EU + NA)": {"lat": 45.0, "lng": -25.0, "zoom": 1.6},
    "Europe":             {"lat": 51.0, "lng":  10.0, "zoom": 3.4},
    "North America":      {"lat": 41.0, "lng": -95.0, "zoom": 3.0},
}

st.set_page_config(
    page_title="GreenShift · Carbon-Aware Compute",
    page_icon="◐",
    layout="wide",
    initial_sidebar_state="collapsed",
)


# ---------------------------------------------------------------------------
# Theme — heavy custom CSS. Streamlit's stock chrome is hidden where it
# clashes with the control-room aesthetic; we keep widgets but restyle them.
# ---------------------------------------------------------------------------

THEME_CSS = """
<style>
@import url('https://fonts.googleapis.com/css2?family=Bricolage+Grotesque:opsz,wght@12..96,300;12..96,400;12..96,500;12..96,600;12..96,700;12..96,800&family=JetBrains+Mono:ital,wght@0,300;0,400;0,500;0,600;0,700;1,400&display=swap');

:root {
    --bg-0:        #07080b;
    --bg-1:        #0d1014;
    --bg-2:        #12161c;
    --bg-3:        #1a1f28;
    --line:        #1f2632;
    --line-soft:   #161b23;
    --text-1:      #f3f6fa;
    --text-2:      #a8b2c1;
    --text-3:      #6b7585;
    --text-4:      #424b59;
    --acc-clean:   #bef264;
    --acc-bright:  #d9f99d;
    --acc-warn:    #fbbf24;
    --acc-alert:   #f87171;
    --acc-cool:    #38bdf8;
    --acc-violet:  #c4b5fd;
    --display:     'Bricolage Grotesque', ui-sans-serif, system-ui, sans-serif;
    --mono:        'JetBrains Mono', ui-monospace, 'SF Mono', Menlo, monospace;
}

/* --- App chrome --- */
html, body, [class*="stApp"] {
    background: var(--bg-0);
    color: var(--text-1);
    font-family: var(--display);
    font-feature-settings: "ss01", "ss02", "cv02";
}
[data-testid="stHeader"] { background: transparent; }
[data-testid="stToolbar"] { right: 1rem; }
section.main > div.block-container {
    padding: 1.4rem 2.2rem 4rem 2.2rem;
    max-width: 100%;
}
[data-testid="stSidebar"] {
    background: var(--bg-1);
    border-right: 1px solid var(--line);
}

/* --- Top brand bar --- */
.gs-topbar {
    display: grid;
    grid-template-columns: auto 1fr auto;
    gap: 1.4rem;
    align-items: center;
    padding: 0.6rem 0 1rem 0;
    border-bottom: 1px solid var(--line);
    margin-bottom: 1.5rem;
}
.gs-mark {
    display: flex; align-items: center; gap: 0.7rem;
    font-family: var(--display);
    font-weight: 800;
    font-size: 1.85rem;
    letter-spacing: -0.04em;
    line-height: 1;
}
.gs-mark .gs-mark-dot {
    width: 14px; height: 14px; border-radius: 50%;
    background: var(--acc-clean);
    box-shadow: 0 0 14px var(--acc-clean), 0 0 30px rgba(190,242,100,0.35);
}
.gs-mark .gs-mark-shift {
    color: var(--acc-clean);
    font-style: italic;
    font-weight: 500;
}
.gs-tagline {
    font-family: var(--mono);
    font-size: 0.74rem;
    letter-spacing: 0.18em;
    text-transform: uppercase;
    color: var(--text-3);
    line-height: 1.3;
    text-align: center;
}
.gs-tagline strong { color: var(--text-2); font-weight: 500; }
.gs-status {
    display: flex; align-items: center; gap: 0.55rem;
    font-family: var(--mono);
    font-size: 0.72rem;
    letter-spacing: 0.12em;
    text-transform: uppercase;
    color: var(--text-2);
}
.gs-status .gs-pulse {
    width: 8px; height: 8px; border-radius: 50%;
    background: var(--acc-clean);
    box-shadow: 0 0 0 0 rgba(190,242,100,0.7);
    animation: gs-pulse 2.2s infinite cubic-bezier(0.4, 0, 0.6, 1);
}
@keyframes gs-pulse {
    0%   { box-shadow: 0 0 0 0 rgba(190,242,100,0.55); }
    70%  { box-shadow: 0 0 0 10px rgba(190,242,100,0); }
    100% { box-shadow: 0 0 0 0 rgba(190,242,100,0); }
}

/* --- Section headings --- */
.gs-section {
    display: flex; align-items: baseline; justify-content: space-between;
    gap: 1rem;
    margin: 2.4rem 0 1rem 0;
    padding-bottom: 0.45rem;
    border-bottom: 1px solid var(--line-soft);
}
.gs-section:first-child { margin-top: 0; }
.gs-section h2 {
    font-family: var(--display);
    font-weight: 700;
    font-size: 1.55rem;
    letter-spacing: -0.025em;
    margin: 0;
    color: var(--text-1);
}
.gs-section .gs-eyebrow {
    font-family: var(--mono);
    font-size: 0.7rem;
    letter-spacing: 0.22em;
    text-transform: uppercase;
    color: var(--text-3);
}

/* --- KPI strip --- */
.gs-kpis {
    display: grid;
    grid-template-columns: repeat(4, 1fr);
    gap: 0;
    border: 1px solid var(--line);
    border-radius: 6px;
    overflow: hidden;
    background: linear-gradient(180deg, var(--bg-1) 0%, var(--bg-2) 100%);
}
.gs-kpi {
    padding: 1.05rem 1.25rem;
    border-right: 1px solid var(--line);
    position: relative;
}
.gs-kpi:last-child { border-right: none; }
.gs-kpi .gs-kpi-label {
    font-family: var(--mono);
    font-size: 0.66rem;
    letter-spacing: 0.22em;
    text-transform: uppercase;
    color: var(--text-3);
    margin-bottom: 0.35rem;
}
.gs-kpi .gs-kpi-value {
    font-family: var(--display);
    font-weight: 700;
    font-size: 2.1rem;
    line-height: 1;
    letter-spacing: -0.035em;
    color: var(--text-1);
    display: flex; align-items: baseline; gap: 0.3rem;
}
.gs-kpi .gs-kpi-unit {
    font-family: var(--mono);
    font-weight: 400;
    font-size: 0.7rem;
    letter-spacing: 0.12em;
    text-transform: uppercase;
    color: var(--text-3);
}
.gs-kpi .gs-kpi-sub {
    font-family: var(--mono);
    font-size: 0.7rem;
    color: var(--text-2);
    margin-top: 0.4rem;
    letter-spacing: 0.04em;
}
.gs-kpi.is-clean .gs-kpi-value { color: var(--acc-clean); }
.gs-kpi.is-warn  .gs-kpi-value { color: var(--acc-warn); }
.gs-kpi.is-alert .gs-kpi-value { color: var(--acc-alert); }
.gs-kpi.is-cool  .gs-kpi-value { color: var(--acc-cool); }

/* --- Region cards --- */
.gs-grid {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(340px, 1fr));
    gap: 0.85rem;
}
.gs-card {
    background: linear-gradient(180deg, var(--bg-1) 0%, var(--bg-2) 100%);
    border: 1px solid var(--line);
    border-radius: 6px;
    padding: 0.95rem 1rem 1rem 1rem;
    position: relative;
    overflow: hidden;
    transition: border-color 0.2s ease, transform 0.2s ease;
}
.gs-card:hover {
    border-color: var(--bg-3);
    transform: translateY(-1px);
}
.gs-card::before {
    content: "";
    position: absolute; top: 0; left: 0; right: 0; height: 2px;
    background: var(--ramp-color, var(--text-4));
    box-shadow: 0 0 14px var(--ramp-color, transparent);
}
.gs-card.is-stale { opacity: 0.65; }
.gs-card.is-stale::after {
    content: "STALE"; position: absolute; top: 0.5rem; right: 0.7rem;
    font-family: var(--mono); font-size: 0.58rem; letter-spacing: 0.18em;
    color: var(--acc-warn);
    border: 1px solid var(--acc-warn);
    border-radius: 2px; padding: 1px 5px;
}
.gs-card .gs-card-head {
    display: flex; align-items: baseline; justify-content: space-between;
    gap: 0.5rem;
    margin-bottom: 0.85rem;
}
.gs-card .gs-card-code {
    font-family: var(--mono);
    font-weight: 600;
    font-size: 0.68rem;
    letter-spacing: 0.22em;
    color: var(--text-3);
}
.gs-card .gs-card-name {
    font-family: var(--display);
    font-weight: 700;
    font-size: 1.1rem;
    letter-spacing: -0.02em;
    color: var(--text-1);
    line-height: 1.05;
}
.gs-card .gs-card-flag {
    font-size: 0.95rem;
    font-family: var(--mono);
    color: var(--text-3);
    letter-spacing: 0.05em;
}
.gs-card .gs-headline {
    display: flex; align-items: baseline; gap: 0.5rem;
    margin: 0.2rem 0 0.9rem 0;
}
.gs-card .gs-headline-num {
    font-family: var(--display);
    font-weight: 800;
    font-size: 2.55rem;
    letter-spacing: -0.045em;
    line-height: 0.95;
    color: var(--ramp-color, var(--text-1));
    text-shadow: 0 0 22px color-mix(in srgb, var(--ramp-color, transparent) 35%, transparent);
}
.gs-card .gs-headline-unit {
    font-family: var(--mono);
    font-size: 0.62rem;
    letter-spacing: 0.18em;
    text-transform: uppercase;
    color: var(--text-3);
}
.gs-card .gs-source {
    font-family: var(--mono);
    font-size: 0.62rem;
    letter-spacing: 0.16em;
    text-transform: uppercase;
    color: var(--text-3);
    margin-bottom: 0.7rem;
}
.gs-card .gs-source .gs-tag {
    color: var(--text-2);
    border: 1px solid var(--line);
    border-radius: 2px;
    padding: 1px 6px;
}
.gs-card .gs-source .gs-tag.live { color: var(--acc-clean); border-color: rgba(190,242,100,0.4); }
.gs-card .gs-source .gs-tag.fb   { color: var(--acc-warn); border-color: rgba(251,191,36,0.4); }
.gs-card .gs-meter {
    height: 4px; background: var(--bg-3); border-radius: 2px;
    overflow: hidden; margin: 0.4rem 0 0.85rem 0;
}
.gs-card .gs-meter > span {
    display: block; height: 100%;
    background: linear-gradient(90deg, var(--acc-clean), var(--acc-warn));
}
.gs-card .gs-rows {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 0.35rem 1rem;
    font-family: var(--mono);
    font-size: 0.74rem;
}
.gs-card .gs-row {
    display: flex; justify-content: space-between; gap: 0.5rem;
    padding: 0.18rem 0;
    border-bottom: 1px dashed var(--line-soft);
}
.gs-card .gs-row:last-child, .gs-card .gs-row.last { border-bottom: none; }
.gs-card .gs-row .gs-k { color: var(--text-3); letter-spacing: 0.08em; text-transform: uppercase; font-size: 0.62rem; }
.gs-card .gs-row .gs-v { color: var(--text-1); font-feature-settings: "tnum"; }
.gs-card .gs-row .gs-v.dim { color: var(--text-3); }
.gs-card .gs-row .gs-v.warn { color: var(--acc-warn); }
.gs-card .gs-row .gs-v.alert { color: var(--acc-alert); }
.gs-card .gs-row .gs-v.cool { color: var(--acc-cool); }
.gs-card .gs-row .gs-v.clean { color: var(--acc-clean); }
.gs-card .gs-narrative {
    font-family: var(--display);
    font-size: 0.78rem;
    color: var(--text-2);
    line-height: 1.45;
    margin: 0.85rem 0 0.4rem 0;
    padding-top: 0.7rem;
    border-top: 1px solid var(--line-soft);
    font-style: italic;
}
.gs-card .gs-flags {
    display: flex; gap: 0.3rem; flex-wrap: wrap;
    margin-top: 0.6rem;
}
.gs-card .gs-flag {
    font-family: var(--mono);
    font-size: 0.58rem;
    letter-spacing: 0.18em;
    text-transform: uppercase;
    padding: 2px 7px;
    border-radius: 2px;
    border: 1px solid var(--line);
    color: var(--text-3);
}
.gs-card .gs-flag.neg   { color: var(--acc-cool); border-color: rgba(56,189,248,0.45); }
.gs-card .gs-flag.low   { color: var(--acc-clean); border-color: rgba(190,242,100,0.45); }
.gs-card .gs-flag.gpu   { color: var(--acc-violet); border-color: rgba(196,181,253,0.45); }
.gs-card .gs-flag.idx   { color: var(--text-2); }

/* --- Legend strip --- */
.gs-legend {
    display: flex; align-items: center; gap: 0.5rem;
    font-family: var(--mono);
    font-size: 0.62rem;
    letter-spacing: 0.16em;
    text-transform: uppercase;
    color: var(--text-3);
}
.gs-legend .gs-bar {
    height: 8px; width: 220px; border-radius: 4px;
    background: linear-gradient(90deg,
        rgb(34,197,94) 0%,
        rgb(132,204,22) 18%,
        rgb(250,204,21) 38%,
        rgb(249,115,22) 64%,
        rgb(220,38,38) 88%,
        rgb(127,29,29) 100%);
    border: 1px solid var(--line);
}

/* --- Streamlit widget tweaks --- */
.stTabs [data-baseweb="tab-list"] {
    gap: 0; border-bottom: 1px solid var(--line);
    margin-bottom: 0.5rem;
}
.stTabs [data-baseweb="tab"] {
    background: transparent;
    color: var(--text-3);
    font-family: var(--mono);
    font-size: 0.74rem;
    letter-spacing: 0.18em;
    text-transform: uppercase;
    border-radius: 0;
    border-bottom: 2px solid transparent;
    padding: 0.6rem 1.1rem;
}
.stTabs [aria-selected="true"] {
    color: var(--text-1);
    border-bottom-color: var(--acc-clean);
    background: transparent;
}
.stRadio > label, .stSelectbox > label {
    font-family: var(--mono);
    font-size: 0.66rem;
    letter-spacing: 0.18em;
    text-transform: uppercase;
    color: var(--text-3);
}
[data-testid="stMetricValue"] {
    font-family: var(--display);
    font-weight: 700;
    letter-spacing: -0.02em;
    color: var(--text-1);
}
[data-testid="stMetricLabel"] {
    font-family: var(--mono);
    font-size: 0.66rem;
    letter-spacing: 0.18em;
    text-transform: uppercase;
    color: var(--text-3);
}
[data-testid="stDataFrame"] { border: 1px solid var(--line); border-radius: 4px; }

/* --- Subtle grid backdrop --- */
.gs-backdrop {
    position: fixed; inset: 0; pointer-events: none; z-index: 0;
    background-image:
        radial-gradient(rgba(190,242,100,0.04) 1px, transparent 1px),
        radial-gradient(rgba(56,189,248,0.025) 1px, transparent 1px);
    background-size: 56px 56px, 28px 28px;
    background-position: 0 0, 14px 14px;
    mask-image: radial-gradient(ellipse at top, black 30%, transparent 80%);
}
section.main > div.block-container { position: relative; z-index: 1; }

</style>
"""

st.markdown(THEME_CSS, unsafe_allow_html=True)
st.markdown('<div class="gs-backdrop"></div>', unsafe_allow_html=True)


# ---------------------------------------------------------------------------
# Backend helpers
# ---------------------------------------------------------------------------

def _client() -> httpx.Client:
    return httpx.Client(base_url=API_URL, timeout=HTTP_TIMEOUT)


@st.cache_data(ttl=45, show_spinner=False)
def fetch_live() -> dict[str, Any] | None:
    try:
        with _client() as c:
            r = c.get("/live", timeout=60.0)
            r.raise_for_status()
            return r.json()
    except httpx.HTTPError:
        return None


@st.cache_data(ttl=60, show_spinner=False)
def fetch_sustainability() -> dict[str, Any] | None:
    try:
        with _client() as c:
            r = c.get("/sustainability", timeout=30.0)
            r.raise_for_status()
            return r.json()
    except httpx.HTTPError:
        return None


@st.cache_data(ttl=20, show_spinner=False)
def fetch_load() -> dict[str, Any] | None:
    try:
        with _client() as c:
            r = c.get("/load")
            r.raise_for_status()
            return r.json()
    except httpx.HTTPError:
        return None


@st.cache_data(ttl=20, show_spinner=False)
def fetch_decisions(team: str | None = None, limit: int = 1) -> list[dict[str, Any]]:
    params: dict[str, Any] = {"limit": limit}
    if team:
        params["team"] = team
    try:
        with _client() as c:
            r = c.get("/decisions", params=params)
            r.raise_for_status()
            return r.json()
    except httpx.HTTPError:
        return []


def fetch_budget(team: str) -> dict[str, Any] | None:
    try:
        with _client() as c:
            r = c.get(f"/budgets/{team}")
            r.raise_for_status()
            return r.json()
    except httpx.HTTPError:
        return None


# ---------------------------------------------------------------------------
# Color / formatting helpers
# ---------------------------------------------------------------------------

def lerp(a: tuple[int, int, int], b: tuple[int, int, int], t: float) -> tuple[int, int, int]:
    return (
        int(a[0] + (b[0] - a[0]) * t),
        int(a[1] + (b[1] - a[1]) * t),
        int(a[2] + (b[2] - a[2]) * t),
    )


def intensity_color(value: float) -> tuple[int, int, int]:
    """Map a gCO2/kWh value to an RGB triple along RAMP_STOPS."""
    if value <= RAMP_STOPS[0][0]:
        return RAMP_STOPS[0][1]
    for (lo_v, lo_c), (hi_v, hi_c) in zip(RAMP_STOPS, RAMP_STOPS[1:]):
        if value <= hi_v:
            t = (value - lo_v) / (hi_v - lo_v) if hi_v > lo_v else 0.0
            return lerp(lo_c, hi_c, t)
    return RAMP_STOPS[-1][1]


def rgb_css(rgb: tuple[int, int, int], a: float = 1.0) -> str:
    return f"rgba({rgb[0]},{rgb[1]},{rgb[2]},{a:.2f})"


def fmt(value: Any, suffix: str = "", digits: int = 0, dash: str = "—") -> str:
    if value is None:
        return dash
    try:
        f = float(value)
    except (TypeError, ValueError):
        return str(value)
    if digits == 0:
        return f"{f:,.0f}{suffix}"
    return f"{f:,.{digits}f}{suffix}"


def fmt_iso(value: str | None) -> str:
    if not value:
        return "—"
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt.astimezone(timezone.utc).strftime("%H:%M UTC · %d %b")
    except (ValueError, AttributeError):
        return value


def continent_of(region: dict[str, Any]) -> str:
    code: str = region["region"]
    if code.startswith("US-") or code.startswith("CA-"):
        return "North America"
    return "Europe"


# ---------------------------------------------------------------------------
# TOP BAR
# ---------------------------------------------------------------------------

live = fetch_live()
load_snap = fetch_load()
fetched_label = "—"
if live and live.get("fetched_at"):
    try:
        dt = datetime.fromisoformat(live["fetched_at"].replace("Z", "+00:00"))
        fetched_label = dt.astimezone(timezone.utc).strftime("%H:%M:%S UTC")
    except ValueError:
        pass

regions: list[dict[str, Any]] = (live or {}).get("regions", []) or []

st.markdown(
    f"""
    <div class="gs-topbar">
        <div class="gs-mark">
            <span class="gs-mark-dot"></span>
            green<span class="gs-mark-shift">shift</span>
        </div>
        <div class="gs-tagline">
            <strong>Carbon-aware compute scheduler</strong> · live grid telemetry across
            {len([r for r in regions if continent_of(r) == 'Europe'])} EU + {len([r for r in regions if continent_of(r) == 'North America'])} NA zones
        </div>
        <div class="gs-status">
            <span class="gs-pulse"></span>
            <span>API · {API_URL.replace('http://', '').replace('https://', '')}</span>
            <span style="color: var(--text-4); padding: 0 0.6rem;">·</span>
            <span>FETCHED {fetched_label}</span>
        </div>
    </div>
    """,
    unsafe_allow_html=True,
)


# ---------------------------------------------------------------------------
# MAIN TABS
# ---------------------------------------------------------------------------

tab_grid, tab_sustain, tab_trace, tab_waterfall, tab_budget = st.tabs(
    [
        "◐ GRID  STATUS",
        "◉ SUSTAINABILITY",
        "▣ DECISION  TRACE",
        "≡ CARBON  WATERFALL",
        "◇ TEAM  BUDGET",
    ]
)


# ===========================================================================
# TAB 1: GRID STATUS — map + KPI strip + region grid
# ===========================================================================

with tab_grid:
    if not regions:
        st.warning(
            "No live data yet. Make sure the API is up at "
            f"`{API_URL}` and that `GET /live` returns regions."
        )
    else:
        # ---- KPI strip --------------------------------------------------
        cleanest = min(regions, key=lambda r: r["intensity_g_per_kwh"])
        dirtiest = max(regions, key=lambda r: r["intensity_g_per_kwh"])
        avg_intensity = sum(r["intensity_g_per_kwh"] for r in regions) / len(regions)
        negative_price_count = sum(1 for r in regions if r.get("is_negative_price"))
        low_price_count = sum(1 for r in regions if r.get("is_low_price"))
        renewable_avg = sum(r.get("renewable_share_pct", 0) for r in regions) / len(regions)
        fleet_util = (load_snap or {}).get("fleet_utilization", 0.0)

        st.markdown(
            f"""
            <div class="gs-kpis">
                <div class="gs-kpi is-clean">
                    <div class="gs-kpi-label">Cleanest zone now</div>
                    <div class="gs-kpi-value">{cleanest['intensity_g_per_kwh']:.0f}<span class="gs-kpi-unit">gCO₂/kWh</span></div>
                    <div class="gs-kpi-sub">{cleanest['display_name']} · {cleanest['region']}</div>
                </div>
                <div class="gs-kpi is-warn">
                    <div class="gs-kpi-label">Fleet average intensity</div>
                    <div class="gs-kpi-value">{avg_intensity:.0f}<span class="gs-kpi-unit">gCO₂/kWh</span></div>
                    <div class="gs-kpi-sub">renewable share · {renewable_avg:.0f}%</div>
                </div>
                <div class="gs-kpi is-cool">
                    <div class="gs-kpi-label">Curtailment opportunities</div>
                    <div class="gs-kpi-value">{negative_price_count}<span class="gs-kpi-unit">neg / {low_price_count} low</span></div>
                    <div class="gs-kpi-sub">zones with negative or sub-€10 prices</div>
                </div>
                <div class="gs-kpi is-alert">
                    <div class="gs-kpi-label">Dirtiest zone now</div>
                    <div class="gs-kpi-value">{dirtiest['intensity_g_per_kwh']:.0f}<span class="gs-kpi-unit">gCO₂/kWh</span></div>
                    <div class="gs-kpi-sub">{dirtiest['display_name']} · fleet util {fleet_util*100:.0f}%</div>
                </div>
            </div>
            """,
            unsafe_allow_html=True,
        )

        # ---- Map section -------------------------------------------------
        st.markdown(
            """
            <div class="gs-section">
                <div>
                    <div class="gs-eyebrow">Layer 01 · live energy map</div>
                    <h2>Transcontinental grid intensity</h2>
                </div>
                <div class="gs-legend">
                    <span>0</span>
                    <div class="gs-bar"></div>
                    <span>800+ gCO₂/kWh</span>
                </div>
            </div>
            """,
            unsafe_allow_html=True,
        )

        view_label = st.radio(
            "Continent view",
            list(VIEW_PRESETS.keys()),
            horizontal=True,
            label_visibility="collapsed",
        )
        view_cfg = VIEW_PRESETS[view_label]

        map_rows = []
        for r in regions:
            color = list(intensity_color(r["intensity_g_per_kwh"])) + [220]
            map_rows.append({
                **r,
                "color": color,
                "radius": max(60_000, 60_000 + r["intensity_g_per_kwh"] * 200),
                "label": f"{r['region']}  {r['intensity_g_per_kwh']:.0f}",
                "headline": (
                    f"{r['display_name']} ({r['region']})\\n"
                    f"{r['intensity_g_per_kwh']:.0f} gCO₂/kWh · {r['intensity_source']}\\n"
                    f"renewables {r.get('renewable_share_pct', 0):.0f}% · "
                    f"price €{r.get('day_ahead_price_eur_per_mwh', 0):.1f}/MWh"
                ),
            })
        map_df = pd.DataFrame(map_rows)

        scatter = pdk.Layer(
            "ScatterplotLayer",
            data=map_df,
            get_position="[lng, lat]",
            get_fill_color="color",
            get_radius="radius",
            radius_min_pixels=8,
            radius_max_pixels=46,
            stroked=True,
            get_line_color=[255, 255, 255, 110],
            line_width_min_pixels=1,
            pickable=True,
            opacity=0.85,
        )

        # Pulse layer fires on negative-price zones — those are the ones
        # the optimizer actively prefers, and we want them screaming on
        # the map. Static scatter renders at 1.6× radius behind it.
        pulse_df = map_df[map_df["is_negative_price"] == True]  # noqa: E712
        layers = [scatter]
        if not pulse_df.empty:
            pulse = pdk.Layer(
                "ScatterplotLayer",
                data=pulse_df,
                get_position="[lng, lat]",
                get_fill_color=[56, 189, 248, 80],
                get_radius="radius * 2.2",
                radius_min_pixels=18,
                radius_max_pixels=80,
                stroked=True,
                get_line_color=[56, 189, 248, 220],
                line_width_min_pixels=2,
                pickable=False,
                opacity=0.5,
            )
            layers.insert(0, pulse)

        labels = pdk.Layer(
            "TextLayer",
            data=map_df,
            get_position="[lng, lat]",
            get_text="label",
            get_size=12,
            get_color=[245, 247, 250, 230],
            get_alignment_baseline="'top'",
            get_text_anchor="'start'",
            get_pixel_offset=[14, -4],
            font_family="JetBrains Mono",
            font_weight=600,
            background=True,
            get_background_color=[10, 13, 18, 200],
            background_padding=[6, 3, 6, 3],
        )
        layers.append(labels)

        view_state = pdk.ViewState(
            latitude=view_cfg["lat"],
            longitude=view_cfg["lng"],
            zoom=view_cfg["zoom"],
            pitch=0,
            bearing=0,
        )
        st.pydeck_chart(
            pdk.Deck(
                map_style="dark",
                layers=layers,
                initial_view_state=view_state,
                tooltip={
                    "html": (
                        "<div style='font-family: JetBrains Mono, monospace; "
                        "font-size: 11px; padding: 6px 8px; line-height: 1.5;'>"
                        "<div style='font-size: 13px; font-weight: 700; "
                        "color: #f3f6fa; margin-bottom: 4px;'>{display_name}</div>"
                        "<div style='color: #94a0b1;'>"
                        "<b style='color:#bef264'>{intensity_g_per_kwh}</b> gCO₂/kWh "
                        "· src <b>{intensity_source}</b><br/>"
                        "renewables <b>{renewable_share_pct}</b>% "
                        "· fossil <b>{fossil_pct}</b>%<br/>"
                        "DA price €<b>{day_ahead_price_eur_per_mwh}</b>/MWh"
                        "</div></div>"
                    ),
                    "style": {
                        "backgroundColor": "#0d1014",
                        "border": "1px solid #1f2632",
                        "color": "#f3f6fa",
                    },
                },
            ),
            height=560,
        )

        # ---- Region grid -------------------------------------------------
        st.markdown(
            """
            <div class="gs-section">
                <div>
                    <div class="gs-eyebrow">Layer 02 · per-zone telemetry</div>
                    <h2>Live region readouts</h2>
                </div>
                <div class="gs-eyebrow">all fields · LiveRegionState</div>
            </div>
            """,
            unsafe_allow_html=True,
        )

        continent_filter = st.radio(
            "Continent",
            ["All", "Europe", "North America"],
            horizontal=True,
            label_visibility="collapsed",
        )

        sort_options = {
            "Intensity ↑ (cleanest first)": ("intensity_g_per_kwh", False),
            "Intensity ↓ (dirtiest first)": ("intensity_g_per_kwh", True),
            "Renewable share ↓": ("renewable_share_pct", True),
            "Day-ahead price ↑": ("day_ahead_price_eur_per_mwh", False),
            "Region code (A→Z)": ("region", False),
        }
        sort_label = st.selectbox(
            "Sort by",
            list(sort_options.keys()),
            label_visibility="collapsed",
        )
        sort_key, reverse = sort_options[sort_label]

        filtered = regions
        if continent_filter != "All":
            filtered = [r for r in regions if continent_of(r) == continent_filter]
        filtered = sorted(filtered, key=lambda r: r.get(sort_key) or 0, reverse=reverse)

        cards_html: list[str] = []
        for r in filtered:
            intensity = r["intensity_g_per_kwh"]
            color = intensity_color(intensity)
            css_color = rgb_css(color)
            renewable_pct = max(0.0, min(100.0, r.get("renewable_share_pct", 0)))

            # Source tag styling
            src = r.get("intensity_source", "")
            src_class = "fb" if src == "fallback" else "live"

            flags_html: list[str] = []
            if r.get("is_negative_price"):
                flags_html.append('<span class="gs-flag neg">NEG  PRICE</span>')
            elif r.get("is_low_price"):
                flags_html.append('<span class="gs-flag low">LOW  PRICE</span>')
            if r.get("intensity_index"):
                flags_html.append(
                    f'<span class="gs-flag idx">IDX  {r["intensity_index"].upper()}</span>'
                )
            if r.get("gpu_provider"):
                flags_html.append(
                    f'<span class="gs-flag gpu">GPU  {r["gpu_provider"].upper()}</span>'
                )

            # Mix breakdown — rendered as a compact row
            wind = r.get("wind_mw") or 0
            solar = r.get("solar_mw") or 0
            nuclear = r.get("nuclear_mw") or 0
            fossil = r.get("fossil_mw") or 0
            total = r.get("total_generation_mw") or 0

            # Each row of the data table
            rows = [
                ("FOSSIL  %",   fmt(r.get("fossil_pct"), "%", 1), "warn" if (r.get("fossil_pct") or 0) > 50 else ""),
                ("RENEW  %",    fmt(renewable_pct, "%", 0), "clean" if renewable_pct > 50 else ""),
                ("DA  PRICE",   f"€{fmt(r.get('day_ahead_price_eur_per_mwh'), '', 1)}", "cool" if r.get("is_negative_price") else ""),
                ("SYS  PRICE",  ("—" if r.get("system_price_eur_per_mwh") is None else f"€{fmt(r.get('system_price_eur_per_mwh'), '', 1)}"), "dim"),
                ("WIND  MW",    fmt(wind), ""),
                ("SOLAR  MW",   fmt(solar), ""),
                ("NUKE  MW",    fmt(nuclear), ""),
                ("FOSSIL  MW",  fmt(fossil), "warn" if fossil > 0 else "dim"),
                ("TOTAL  MW",   fmt(total), ""),
                ("WIND  m/s",   fmt(r.get("wind_speed_ms"), "", 1), ""),
                ("CLOUD  %",    fmt(r.get("cloud_cover_pct"), "%", 0), ""),
                ("GHI  W/m²",   fmt(r.get("solar_ghi_w_m2"), "", 0), ""),
                ("CPU  $/h",    ("—" if r.get("spot_price_usd_per_hour") is None else f"${fmt(r.get('spot_price_usd_per_hour'), '', 3)}"), "dim"),
                ("GPU  $/h",    ("—" if r.get("gpu_spot_price_usd_per_hour") is None else f"${fmt(r.get('gpu_spot_price_usd_per_hour'), '', 2)}"), "dim"),
                ("HETZNER  €",  ("—" if r.get("hetzner_price_eur_per_hour") is None else f"€{fmt(r.get('hetzner_price_eur_per_hour'), '', 3)}"), "dim"),
                ("GCP  $/h",    ("—" if r.get("gcp_price_usd_per_hour") is None else f"${fmt(r.get('gcp_price_usd_per_hour'), '', 3)}"), "dim"),
            ]
            rows_html = "".join(
                f'<div class="gs-row"><span class="gs-k">{k}</span>'
                f'<span class="gs-v {cls}">{v}</span></div>'
                for k, v, cls in rows
            )

            narrative = r.get("weather_narrative") or ""
            weather_src = r.get("weather_source") or ""
            narrative_html = ""
            if narrative:
                narrative_html = (
                    f'<div class="gs-narrative">"{narrative}" <span style="color: var(--text-4); '
                    f'font-style: normal; font-family: var(--mono); font-size: 0.62rem; '
                    f'letter-spacing: 0.16em;">— {weather_src.upper()}</span></div>'
                )

            stale_class = " is-stale" if r.get("stale") else ""
            continent = continent_of(r)
            cards_html.append(
                f'''
                <div class="gs-card{stale_class}" style="--ramp-color: {css_color};">
                    <div class="gs-card-head">
                        <div>
                            <div class="gs-card-code">{r['region']}  ·  {continent.upper()}</div>
                            <div class="gs-card-name">{r['display_name']}</div>
                        </div>
                        <div class="gs-card-flag">{r.get('lat', 0):.1f}°, {r.get('lng', 0):.1f}°</div>
                    </div>
                    <div class="gs-headline">
                        <span class="gs-headline-num">{intensity:.0f}</span>
                        <span class="gs-headline-unit">gCO₂/kWh</span>
                    </div>
                    <div class="gs-source">
                        <span class="gs-tag {src_class}">{src.upper() or "PENDING"}</span>
                        &nbsp;as of {fmt_iso(r.get("as_of"))}
                    </div>
                    <div class="gs-meter"><span style="width: {renewable_pct:.0f}%"></span></div>
                    <div class="gs-rows">{rows_html}</div>
                    {narrative_html}
                    <div class="gs-flags">{"".join(flags_html)}</div>
                </div>
                '''
            )

        st.markdown(
            f'<div class="gs-grid">{"".join(cards_html)}</div>',
            unsafe_allow_html=True,
        )

        # ---- SMARD subregion strip (DE only) ---------------------------
        de = next((r for r in regions if r["region"] == "DE"), None)
        if de and de.get("subregion_intensity"):
            st.markdown(
                """
                <div class="gs-section">
                    <div>
                        <div class="gs-eyebrow">Layer 03 · DE control zones</div>
                        <h2>SMARD TSO subregion intensity</h2>
                    </div>
                    <div class="gs-eyebrow">Bundesnetzagentur · 4 zones</div>
                </div>
                """,
                unsafe_allow_html=True,
            )
            sub_cols = st.columns(len(de["subregion_intensity"]))
            for col, (zone, val) in zip(sub_cols, de["subregion_intensity"].items()):
                col.metric(zone, f"{val:.0f} gCO₂/kWh")


# ===========================================================================
# TAB 2: SUSTAINABILITY — water, carbon, electrical, embodied, e-waste,
# air quality, regulatory + operator badges. Backed by GET /sustainability.
# ===========================================================================

WATER_STRESS_COLOR = {
    "low":             ("#86efac", "var(--acc-clean)"),
    "low-medium":      ("#bef264", "var(--acc-clean)"),
    "medium-high":     ("#fbbf24", "var(--acc-warn)"),
    "high":            ("#f97316", "var(--acc-warn)"),
    "extremely high":  ("#dc2626", "var(--acc-alert)"),
}
DROUGHT_LABEL = {
    "":        ("none",        "var(--text-3)"),
    "D0":      ("D0 abnl-dry", "var(--acc-warn)"),
    "D1":      ("D1 moderate", "var(--acc-warn)"),
    "D2":      ("D2 severe",   "#f97316"),
    "D3":      ("D3 extreme",  "var(--acc-alert)"),
    "D4":      ("D4 except'l", "var(--acc-alert)"),
    "watch":   ("EU watch",    "var(--acc-warn)"),
    "warning": ("EU warning",  "#f97316"),
    "alert":   ("EU alert",    "var(--acc-alert)"),
}


def aqi_class(aqi: float | None) -> str:
    if aqi is None:
        return "dim"
    if aqi <= 50:
        return "clean"
    if aqi <= 100:
        return ""
    if aqi <= 150:
        return "warn"
    return "alert"


with tab_sustain:
    sustain = fetch_sustainability()
    if not sustain or not sustain.get("regions"):
        st.warning(
            "No sustainability snapshot yet. Make sure the API is up at "
            f"`{API_URL}` and that `GET /sustainability` returns regions."
        )
    else:
        s_regions: list[dict[str, Any]] = sustain["regions"]
        n = len(s_regions)

        # ---- KPI strip --------------------------------------------------
        avg_water = sum(r.get("water_stress_score") or 0 for r in s_regions) / n
        high_water = sum(
            1 for r in s_regions
            if (r.get("water_stress_label") or "") in {"high", "extremely high"}
        )
        avg_renew = sum(
            r.get("country_renewable_share_pct") or 0 for r in s_regions
        ) / n
        embodied_vals = [
            r.get("embodied_kgco2e_reference_server")
            for r in s_regions
            if r.get("embodied_kgco2e_reference_server")
        ]
        avg_embodied = sum(embodied_vals) / len(embodied_vals) if embodied_vals else 0
        avg_recycle = sum(
            r.get("ewaste_recycling_pct") or 0 for r in s_regions
        ) / n
        coc_count = sum(1 for r in s_regions if r.get("eu_coc_participant"))
        cndcp_count = sum(1 for r in s_regions if r.get("cndcp_signatory"))

        st.markdown(
            f"""
            <div class="gs-kpis">
                <div class="gs-kpi is-cool">
                    <div class="gs-kpi-label">Water stress · fleet avg</div>
                    <div class="gs-kpi-value">{avg_water:.1f}<span class="gs-kpi-unit">/ 5  WRI BWS</span></div>
                    <div class="gs-kpi-sub">{high_water} of {n} zones at high+ stress</div>
                </div>
                <div class="gs-kpi is-clean">
                    <div class="gs-kpi-label">Country renewables · avg</div>
                    <div class="gs-kpi-value">{avg_renew:.0f}<span class="gs-kpi-unit">% (World Bank)</span></div>
                    <div class="gs-kpi-sub">EG.ELC.RNEW.ZS · most recent</div>
                </div>
                <div class="gs-kpi is-warn">
                    <div class="gs-kpi-label">Embodied carbon · ref server</div>
                    <div class="gs-kpi-value">{avg_embodied:.0f}<span class="gs-kpi-unit">kg CO₂e (Boavizta)</span></div>
                    <div class="gs-kpi-sub">2× CPU · 12× 32GB RAM · 2× SSD · 4yr</div>
                </div>
                <div class="gs-kpi is-cool">
                    <div class="gs-kpi-label">DC framework adherence</div>
                    <div class="gs-kpi-value">{coc_count}<span class="gs-kpi-unit">CoC · {cndcp_count} CNDCP</span></div>
                    <div class="gs-kpi-sub">e-waste recycling avg · {avg_recycle:.0f}%</div>
                </div>
            </div>
            """,
            unsafe_allow_html=True,
        )

        # ---- Region cards -----------------------------------------------
        st.markdown(
            """
            <div class="gs-section">
                <div>
                    <div class="gs-eyebrow">Layer 04 · per-zone sustainability projection</div>
                    <h2>Water · carbon · electrical · embodied · circular · community</h2>
                </div>
                <div class="gs-eyebrow">~40 sources · CC-BY / public domain</div>
            </div>
            """,
            unsafe_allow_html=True,
        )

        sort_options_s = {
            "Water stress ↓": ("water_stress_score", True),
            "Country renewables ↓": ("country_renewable_share_pct", True),
            "Annual grid EF ↑": ("grid_intensity_annual_g_per_kwh", False),
            "E-waste recycling ↓": ("ewaste_recycling_pct", True),
            "Region code (A→Z)": ("region", False),
        }
        sort_label_s = st.selectbox(
            "Sort sustainability by",
            list(sort_options_s.keys()),
            label_visibility="collapsed",
            key="sort_sustain",
        )
        sort_key_s, reverse_s = sort_options_s[sort_label_s]
        s_sorted = sorted(
            s_regions, key=lambda r: r.get(sort_key_s) or 0, reverse=reverse_s
        )

        cards_s: list[str] = []
        for r in s_sorted:
            ws_label = r.get("water_stress_label") or ""
            ws_score = r.get("water_stress_score")
            ws_color, ws_text = WATER_STRESS_COLOR.get(
                ws_label.lower(), ("var(--text-4)", "var(--text-3)")
            )

            drought = r.get("drought_status") or ""
            d_text, d_color = DROUGHT_LABEL.get(drought, (drought, "var(--text-3)"))

            aqi = r.get("air_quality_aqi")
            aqi_cls = aqi_class(aqi)
            pm25 = r.get("air_quality_pm25_ug_m3")
            no2 = r.get("air_quality_no2_ug_m3")

            # Top accent ramp = water-stress color (re-using card var).
            top_color = ws_color

            grid_live = r.get("grid_intensity_g_per_kwh")
            grid_src = r.get("grid_intensity_source") or "—"
            grid_annual = r.get("grid_intensity_annual_g_per_kwh")
            grid_annual_src = (r.get("grid_intensity_annual_source") or "").replace(
                "_", " "
            )
            country_renew = r.get("country_renewable_share_pct")
            country_ci = r.get("country_grid_intensity_g_per_kwh")
            renew_pct = r.get("renewable_share_pct") or 0
            inv_mt = r.get("regional_emissions_inventory_mt")

            ewaste_pct = r.get("ewaste_recycling_pct")
            ewaste_kg = r.get("ewaste_kg_per_capita")
            embodied = r.get("embodied_kgco2e_reference_server")
            embodied_src = r.get("embodied_source") or "—"
            burden = r.get("community_burden_percentile")
            stream = r.get("streamflow_anomaly_pct")

            badges_html: list[str] = []
            if r.get("eu_coc_participant"):
                badges_html.append('<span class="gs-flag low">EU  CoC</span>')
            if r.get("cndcp_signatory"):
                badges_html.append('<span class="gs-flag low">CNDCP</span>')
            if drought:
                badges_html.append(
                    f'<span class="gs-flag" style="color: {d_color}; '
                    f'border-color: {d_color};">{d_text.upper()}</span>'
                )
            if ws_label:
                badges_html.append(
                    f'<span class="gs-flag" style="color: {ws_color}; '
                    f'border-color: {ws_color};">H₂O  {ws_label.upper()}</span>'
                )

            targets = r.get("operator_targets") or []
            disclosures = r.get("regulatory_disclosures") or []
            tags_html: list[str] = []
            for t in targets[:4]:
                tags_html.append(
                    f'<span class="gs-flag gpu">{t}</span>'
                )
            for d in disclosures[:3]:
                tags_html.append(f'<span class="gs-flag idx">{d}</span>')

            rows_s = [
                ("WATER  BWS",   fmt(ws_score, "", 1) if ws_score is not None else "—",
                 "warn" if (ws_score or 0) >= 3 else "clean" if (ws_score or 0) <= 1 else ""),
                ("DROUGHT",      d_text, "warn" if drought else "dim"),
                ("STREAM  Δ%",   fmt(stream, "%", 0) if stream is not None else "—",
                 "warn" if (stream or 100) < 80 else "clean" if (stream or 100) > 120 else "dim"),
                ("PM2.5  µg/m³", fmt(pm25, "", 1) if pm25 is not None else "—",
                 "warn" if (pm25 or 0) > 25 else ""),
                ("NO₂  µg/m³",   fmt(no2, "", 1) if no2 is not None else "—", ""),
                ("AQI",          fmt(aqi) if aqi is not None else "—", aqi_cls),
                ("EJ  pctile",   fmt(burden, "", 0) if burden is not None else "—",
                 "warn" if (burden or 0) > 75 else "dim"),
                ("ANNUAL  EF",   fmt(grid_annual, " g", 0) if grid_annual is not None else "—", ""),
                ("EF  src",      grid_annual_src or "—", "dim"),
                ("LIVE  CI",     fmt(grid_live, " g", 0) if grid_live is not None else "—", ""),
                ("LIVE  src",    grid_src, "dim"),
                ("CTRY  RENEW",  fmt(country_renew, "%", 0) if country_renew is not None else "—",
                 "clean" if (country_renew or 0) > 50 else ""),
                ("CTRY  CI",     fmt(country_ci, " g", 0) if country_ci is not None else "—", "dim"),
                ("MIX  RENEW",   fmt(renew_pct, "%", 0), "clean" if renew_pct > 50 else ""),
                ("INVENTORY",    fmt(inv_mt, " Mt", 0) if inv_mt is not None else "—", "dim"),
                ("EWASTE  REC",  fmt(ewaste_pct, "%", 0) if ewaste_pct is not None else "—",
                 "clean" if (ewaste_pct or 0) > 45 else ""),
                ("EWASTE  kg/c", fmt(ewaste_kg, "", 1) if ewaste_kg is not None else "—", "dim"),
                ("EMBODIED",     fmt(embodied, " kg", 0) if embodied is not None else "—", ""),
                ("EMB  src",     embodied_src, "dim"),
            ]
            rows_html_s = "".join(
                f'<div class="gs-row"><span class="gs-k">{k}</span>'
                f'<span class="gs-v {cls}">{v}</span></div>'
                for k, v, cls in rows_s
            )

            attribs = r.get("attributions") or []
            attrib_html = ""
            if attribs:
                short = ", ".join(a.split(":", 1)[-1] for a in attribs[:8])
                attrib_html = (
                    f'<div class="gs-narrative" style="font-style: normal; '
                    f'font-family: var(--mono); font-size: 0.62rem; '
                    f'letter-spacing: 0.06em; color: var(--text-3);">'
                    f'sources · {short}</div>'
                )

            tags_block = ""
            if tags_html:
                tags_block = (
                    '<div class="gs-flags" style="margin-top: 0.6rem;">'
                    + "".join(tags_html)
                    + "</div>"
                )

            cards_s.append(
                f'''
                <div class="gs-card" style="--ramp-color: {top_color};">
                    <div class="gs-card-head">
                        <div>
                            <div class="gs-card-code">{r['region']}  ·  SUSTAINABILITY</div>
                            <div class="gs-card-name">{r['display_name']}</div>
                        </div>
                        <div class="gs-card-flag">{(r.get('lat') or 0):.1f}°, {(r.get('lng') or 0):.1f}°</div>
                    </div>
                    <div class="gs-headline">
                        <span class="gs-headline-num" style="color: {ws_color};">
                            {(ws_score if ws_score is not None else 0):.1f}
                        </span>
                        <span class="gs-headline-unit">water · {ws_label or 'unknown'}</span>
                    </div>
                    <div class="gs-source">
                        <span class="gs-tag {'fb' if not ws_label else 'live'}">
                            {(ws_label or 'PENDING').upper()}
                        </span>
                        &nbsp;as of {fmt_iso(r.get("as_of"))}
                    </div>
                    <div class="gs-rows">{rows_html_s}</div>
                    {tags_block}
                    <div class="gs-flags">{"".join(badges_html)}</div>
                    {attrib_html}
                </div>
                '''
            )

        st.markdown(
            f'<div class="gs-grid">{"".join(cards_s)}</div>',
            unsafe_allow_html=True,
        )

        # ---- Methodology + sources strip --------------------------------
        methodology = sustain.get("methodology") or []
        sources = sustain.get("sources") or []
        if methodology or sources:
            st.markdown(
                """
                <div class="gs-section">
                    <div>
                        <div class="gs-eyebrow">Layer 05 · methodology + attribution</div>
                        <h2>Sources cited</h2>
                    </div>
                    <div class="gs-eyebrow">CC-BY · Etalab · OGL · public domain</div>
                </div>
                """,
                unsafe_allow_html=True,
            )
            col_m, col_s = st.columns(2)
            with col_m:
                st.markdown(
                    '<div class="gs-eyebrow" style="margin-bottom: 0.6rem;">'
                    "Methodology</div>",
                    unsafe_allow_html=True,
                )
                for line in methodology:
                    st.markdown(
                        f'<div style="font-family: var(--mono); font-size: 0.72rem; '
                        f'color: var(--text-2); padding: 0.3rem 0; '
                        f'border-bottom: 1px dashed var(--line-soft);">'
                        f"{line}</div>",
                        unsafe_allow_html=True,
                    )
            with col_s:
                st.markdown(
                    '<div class="gs-eyebrow" style="margin-bottom: 0.6rem;">'
                    "Upstreams</div>",
                    unsafe_allow_html=True,
                )
                for src in sources:
                    st.markdown(
                        f'<div style="font-family: var(--mono); font-size: 0.7rem; '
                        f'color: var(--text-3); padding: 0.18rem 0;">· {src}</div>',
                        unsafe_allow_html=True,
                    )


# ===========================================================================
# TAB 3: DECISION TRACE
# ===========================================================================

with tab_trace:
    st.markdown(
        """
        <div class="gs-section">
            <div>
                <div class="gs-eyebrow">Audit · most recent run</div>
                <h2>Decision trace</h2>
            </div>
        </div>
        """,
        unsafe_allow_html=True,
    )

    decisions = fetch_decisions(limit=1)
    if not decisions:
        st.info(
            "No decisions yet. POST a job to `/jobs` to populate this tab — "
            "see `HOW_TO_USE.md` for an example payload."
        )
    else:
        decision = decisions[0]
        components = decision.get("components", {}) or {}

        col_a, col_b, col_c, col_d = st.columns(4)
        col_a.metric("Region", decision.get("region") or "REFUSED")
        col_b.metric("Total carbon (g)", f"{components.get('total_carbon_g', 0):,.1f}")
        col_c.metric("Naive baseline (g)", f"{decision.get('naive_estimate_g', 0):,.1f}")
        col_d.metric(
            "Honest savings (g)",
            f"{decision.get('honest_savings_g', 0):,.1f}",
            delta=f"{decision.get('honest_savings_g', 0):,.1f} g vs naive",
        )

        st.markdown(
            f'<div style="font-family: var(--display); font-size: 1rem; '
            f'color: var(--text-2); margin: 0.8rem 0 1.4rem 0; '
            f'padding: 0.9rem 1.1rem; border-left: 3px solid var(--acc-clean); '
            f'background: var(--bg-1); border-radius: 0 4px 4px 0;">'
            f'<b style="color: var(--text-1);">Explanation:</b> '
            f'{decision.get("explanation", "—")}</div>',
            unsafe_allow_html=True,
        )

        breakdown = pd.DataFrame([{
            "execution_g":     components.get("execution_carbon_g"),
            "transfer_g":      components.get("transfer_carbon_g"),
            "coldstart_g":     components.get("coldstart_carbon_g"),
            "total_g":         components.get("total_carbon_g"),
            "curtailment":     decision.get("curtailment_active"),
            "budget_remain_g": decision.get("budget_remaining_g"),
        }])
        st.dataframe(breakdown, use_container_width=True, hide_index=True)

        rejected = decision.get("rejected_alternatives") or []
        if rejected:
            st.markdown(
                '<div class="gs-eyebrow" style="margin: 1.6rem 0 0.5rem 0;">'
                'Rejected alternatives</div>',
                unsafe_allow_html=True,
            )
            st.dataframe(pd.DataFrame(rejected), use_container_width=True, hide_index=True)


# ===========================================================================
# TAB 3: WATERFALL
# ===========================================================================

with tab_waterfall:
    st.markdown(
        """
        <div class="gs-section">
            <div>
                <div class="gs-eyebrow">Counterfactual breakdown</div>
                <h2>Naive vs honest carbon savings</h2>
            </div>
        </div>
        """,
        unsafe_allow_html=True,
    )

    benchmark_path = Path(__file__).resolve().parent.parent / "benchmarks" / "results.csv"
    labels = ["naive_avg", "minus_marginal", "minus_transfer", "minus_coldstart", "curtailment_only"]

    if benchmark_path.exists():
        # TODO: aggregate bench rows into the 5 waterfall buckets.
        values = [1000, -180, -40, -25, -120]
    else:
        st.info(
            "Run `python scripts/run_benchmark.py` to populate "
            "`benchmarks/results.csv`. Showing illustrative values until then."
        )
        values = [1000, -180, -40, -25, -120]

    fig = go.Figure(
        go.Waterfall(
            name="carbon",
            orientation="v",
            measure=["absolute", "relative", "relative", "relative", "total"],
            x=labels,
            y=values,
            textfont={"family": "JetBrains Mono, monospace", "size": 12, "color": "#f3f6fa"},
            connector={"line": {"color": "#1f2632", "width": 1, "dash": "dot"}},
            increasing={"marker": {"color": "#f87171"}},
            decreasing={"marker": {"color": "#bef264"}},
            totals={"marker": {"color": "#38bdf8"}},
        )
    )
    fig.update_layout(
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        font={"family": "JetBrains Mono, monospace", "color": "#a8b2c1"},
        title={
            "text": "gCO₂ per job · 1k → ~635 g",
            "font": {"family": "Bricolage Grotesque, sans-serif", "size": 18, "color": "#f3f6fa"},
        },
        xaxis={"gridcolor": "#161b23", "linecolor": "#1f2632"},
        yaxis={"gridcolor": "#161b23", "linecolor": "#1f2632", "title": "gCO₂"},
        showlegend=False,
        margin={"t": 60, "b": 50, "l": 50, "r": 30},
    )
    st.plotly_chart(fig, use_container_width=True)


# ===========================================================================
# TAB 4: TEAM BUDGET
# ===========================================================================

with tab_budget:
    st.markdown(
        """
        <div class="gs-section">
            <div>
                <div class="gs-eyebrow">Per-team allocation</div>
                <h2>Carbon budget</h2>
            </div>
        </div>
        """,
        unsafe_allow_html=True,
    )

    selected_team = st.selectbox("Team", TEAMS, index=0, label_visibility="collapsed")
    budget = fetch_budget(selected_team)

    if budget is None:
        st.error(
            f"`/budgets/{selected_team}` is unreachable or unknown. "
            "Confirm the team is seeded in `budgets`."
        )
    else:
        col_a, col_b, col_c, col_d = st.columns(4)
        col_a.metric("Allocated (g)", f"{budget.get('allocated_g', 0):,.0f}")
        col_b.metric("Consumed (g)",  f"{budget.get('consumed_g', 0):,.0f}")
        col_c.metric("Remaining (g)", f"{budget.get('remaining_g', 0):,.0f}")
        overrun = budget.get("projected_overrun_pct", 0.0)
        col_d.metric("Projected overrun", f"{overrun:.1f}%")

        # Burn-down bar (simple HTML)
        consumed = max(0.0, budget.get("consumed_g", 0))
        allocated = max(1.0, budget.get("allocated_g", 1))
        pct = min(100.0, 100.0 * consumed / allocated)
        bar_color = "var(--acc-clean)" if pct < 70 else (
            "var(--acc-warn)" if pct < 100 else "var(--acc-alert)"
        )
        st.markdown(
            f"""
            <div style="margin: 1rem 0 1.4rem 0;">
              <div class="gs-eyebrow" style="margin-bottom: 0.5rem;">
                burn-down · {pct:.1f}% consumed
              </div>
              <div style="height: 12px; background: var(--bg-2); border: 1px solid var(--line);
                          border-radius: 4px; overflow: hidden;">
                <div style="height: 100%; width: {pct:.1f}%; background: {bar_color};
                            box-shadow: 0 0 14px {bar_color};"></div>
              </div>
            </div>
            """,
            unsafe_allow_html=True,
        )

        if overrun > 0:
            recent = fetch_decisions(team=selected_team, limit=10)
            refusals = [d for d in recent if d.get("region") is None]
            if refusals:
                st.markdown(
                    '<div class="gs-eyebrow" style="margin: 1.4rem 0 0.5rem 0; '
                    'color: var(--acc-alert);">latest refusal</div>',
                    unsafe_allow_html=True,
                )
                st.warning(refusals[0].get("explanation", "—"))
