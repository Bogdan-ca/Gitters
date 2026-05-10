"""Insights agent over the simulator's paired decisions.

Pairs each ``-base`` (carbon-blind LB) decision with its ``-gs`` (GreenShift)
twin, aggregates the deltas, and asks the LLM provider chain to produce a
short narrative + 3 bullet observations. Falls back to a deterministic
template when no provider is configured.

The aggregation is the single source of truth for the dashboard's
twin-line cumulative chart, the headline "saved Xg" KPI, and the
LLM payload — that way every panel agrees with every other panel.
"""
from __future__ import annotations

import json
import logging
import os
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from api import agent
from api.contracts import Decision
from api.db.connection import connect
from api.zones import zone_of

log = logging.getLogger("greenshift.insights")

SYSTEM_PROMPT = """You are GreenShift's insights narrator. You receive an \
aggregated comparison of two parallel job streams: a carbon-blind \
production load-balancer (the baseline) and the GreenShift carbon-aware \
optimizer. Both streams ran the SAME jobs through the SAME hydrated grid \
candidates — the only difference is which slot was picked.

The payload also carries an OVERHEAD ledger: how much CO2 GreenShift \
itself burned in the act of deciding (LLM calls, adapter HTTP requests, \
optimizer scoring, DB writes). The "net_saved_total_g" figure is the \
honest delivered savings *after* subtracting GreenShift's pipeline cost. \
"savings_to_overhead_ratio" is how many grams were saved per gram \
GreenShift spent computing.

## Hard rules
1. Use ONLY the numbers, regions, and percentages in the JSON you receive.
2. Do not invent figures, cite "studies", or speculate.
3. If a value is zero or null, do not gloss over it — call it out.
4. Be specific: name regions, quote g of CO2 saved, cite percentages.
5. Never use "I" — narrate as the system.
6. AT LEAST ONE bullet must address overhead (savings_to_overhead_ratio,
   net_saved_total_g, or greenshift_overhead_total_g) so readers see we
   accounted for GreenShift's own cost.

## Output — respond with ONLY this JSON, nothing else
{
  "headline": "<one sentence, <=140 chars: the savings story>",
  "bullets": [
    "<short observation, ~20 words: pick a single concrete pattern>",
    "<short observation, different angle>",
    "<short observation, different angle>"
  ]
}

Bullets should be different in kind: e.g. one about regional preference, \
one about curtailment / negative-price hits, one about overhead vs net \
savings. Order bullets most-impactful first."""


_RECENT_WINDOW_HOURS = 6
_MAX_PAIRS_TO_LLM = 80


# --- aggregation ------------------------------------------------------------


def _strip_suffix(job_id: str) -> tuple[str, str]:
    if job_id.endswith("-base"):
        return job_id[: -len("-base")], "baseline"
    if job_id.endswith("-gs"):
        return job_id[: -len("-gs")], "greenshift"
    return job_id, "other"


async def _recent_decisions(hours: int) -> list[tuple[Decision, str]]:
    """Return ``(Decision, decided_at_iso)`` rows so callers can attach the
    real wall-clock time the decision was committed (vs the *future* slot
    start time on the Decision payload)."""
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    sql = (
        "SELECT payload, decided_at FROM decisions WHERE decided_at >= ? "
        "ORDER BY decided_at DESC LIMIT 2000"
    )
    async with connect() as conn:
        cur = await conn.execute(sql, (since.isoformat(),))
        rows = await cur.fetchall()
    return [
        (Decision.model_validate_json(row["payload"]), row["decided_at"])
        for row in rows
    ]


def _pair(rows: list[tuple[Decision, str]]) -> list[dict[str, Any]]:
    """Group `-base` and `-gs` siblings into one row per base id."""
    bucket: dict[str, dict[str, tuple[Decision, str]]] = defaultdict(dict)
    for d, decided_at in rows:
        base_id, kind = _strip_suffix(d.job_id)
        if kind == "other":
            continue
        bucket[base_id][kind] = (d, decided_at)

    pairs: list[dict[str, Any]] = []
    for base_id, twins in bucket.items():
        b_pair = twins.get("baseline")
        g_pair = twins.get("greenshift")
        if b_pair is None or g_pair is None:
            continue
        b, b_decided_at = b_pair
        g, g_decided_at = g_pair
        baseline_g = b.components.total_carbon_g
        greenshift_g = g.components.total_carbon_g
        baseline_overhead = b.overhead.total_co2_g if b.overhead else 0.0
        greenshift_overhead = g.overhead.total_co2_g if g.overhead else 0.0
        # Net savings is the headline figure: emissions saved minus the
        # carbon spent computing the savings. If GreenShift's overhead
        # ever swamps the savings, this number turns negative and the
        # dashboard makes that visible.
        net_saved = (baseline_g - greenshift_g) - (greenshift_overhead - baseline_overhead)
        # Use the real DB-row decided_at (when the decision committed) rather
        # than the slot's future start_time — otherwise the dashboard's
        # "X seconds ago" labels render as negative numbers.
        decided_at_iso = max(g_decided_at, b_decided_at)
        pairs.append({
            "base_id": base_id,
            # Source region — both twins share the same job source by
            # construction in the simulator, so we read it off whichever
            # decision has it. Older audit rows without source_region fall
            # back to None and the dashboard hides arcs for that pair.
            "source_region": b.source_region or g.source_region,
            "baseline_region": b.region,
            "baseline_g": baseline_g,
            "baseline_overhead_g": round(baseline_overhead, 4),
            "baseline_start": b.start_time.isoformat() if b.start_time else None,
            "greenshift_region": g.region,
            "greenshift_g": greenshift_g,
            "greenshift_overhead_g": round(greenshift_overhead, 4),
            "greenshift_start": g.start_time.isoformat() if g.start_time else None,
            "saved_g": baseline_g - greenshift_g,
            "net_saved_g": round(net_saved, 2),
            "curtailment": g.curtailment_active,
            "negative_price": "negative price" in (g.explanation or "").lower(),
            "decided_at": decided_at_iso,
            # Latest pair drags its full pipeline trace into the dashboard
            # so the user can see "what GreenShift actually did" alongside
            # "what the LB did".
            "greenshift_pipeline": (
                g.overhead.model_dump() if g.overhead else None
            ),
            "baseline_pipeline": (
                b.overhead.model_dump() if b.overhead else None
            ),
            # Per-job LLM narration straight off the agent's chain — surfaced
            # so the dashboard can show *why* this specific decision was made,
            # not just the aggregated insights at the bottom of the panel.
            "greenshift_explanation": (g.explanation or "").strip(),
            "baseline_explanation": (b.explanation or "").strip(),
        })
    pairs.sort(key=lambda p: p["decided_at"], reverse=True)
    return pairs


def _aggregate(pairs: list[dict[str, Any]]) -> dict[str, Any]:
    if not pairs:
        return {
            "pairs_count": 0,
            "baseline_total_g": 0.0,
            "greenshift_total_g": 0.0,
            "saved_total_g": 0.0,
            "saved_pct": 0.0,
            "baseline_avg_g": 0.0,
            "greenshift_avg_g": 0.0,
            "baseline_regions": {},
            "greenshift_regions": {},
            "baseline_zones": {},
            "greenshift_zones": {},
            "zone_savings": [],
            "curtailment_hits": 0,
            "negative_price_hits": 0,
            "best_pair": None,
            "worst_pair": None,
            "baseline_overhead_total_g": 0.0,
            "greenshift_overhead_total_g": 0.0,
            "net_saved_total_g": 0.0,
            "savings_to_overhead_ratio": 0.0,
        }

    baseline_total = sum(p["baseline_g"] for p in pairs)
    greenshift_total = sum(p["greenshift_g"] for p in pairs)
    saved_total = baseline_total - greenshift_total
    saved_pct = (saved_total / baseline_total * 100.0) if baseline_total else 0.0

    # Pairs from before the orchestrator instrumented overhead don't carry
    # pipeline data. Compute the overhead ledger only over pairs that have
    # both sides instrumented so the ratio is fair, then extrapolate the
    # average to the full pair count for the headline net-saved figure.
    instrumented = [
        p for p in pairs
        if p.get("greenshift_pipeline") and p.get("baseline_pipeline")
    ]
    if instrumented:
        instr_baseline_oh = sum(p["baseline_overhead_g"] for p in instrumented)
        instr_gs_oh = sum(p["greenshift_overhead_g"] for p in instrumented)
        instr_saved = sum(p["saved_g"] for p in instrumented)
        instr_count = len(instrumented)
        # Project per-pair averages onto every pair so net_saved is honest
        # over the full sample even when older pairs are uninstrumented.
        avg_baseline_oh = instr_baseline_oh / instr_count
        avg_gs_oh = instr_gs_oh / instr_count
        baseline_overhead_total = avg_baseline_oh * len(pairs)
        greenshift_overhead_total = avg_gs_oh * len(pairs)
        overhead_delta_instr = instr_gs_oh - instr_baseline_oh
        ratio = (instr_saved / overhead_delta_instr) if overhead_delta_instr > 0 else 0.0
    else:
        baseline_overhead_total = 0.0
        greenshift_overhead_total = 0.0
        ratio = 0.0
    overhead_delta = greenshift_overhead_total - baseline_overhead_total
    net_saved_total = saved_total - overhead_delta

    baseline_regions = Counter(p["baseline_region"] for p in pairs if p["baseline_region"])
    greenshift_regions = Counter(p["greenshift_region"] for p in pairs if p["greenshift_region"])

    # Zone-level rollup. Each "data point" in this view covers a whole zone
    # (EU Central, EU North, ...) so totals are robust to single-country
    # outliers and the LLM has fewer, larger buckets to reason about.
    baseline_zones: Counter[str] = Counter()
    greenshift_zones: Counter[str] = Counter()
    zone_baseline_g: dict[str, float] = defaultdict(float)
    zone_greenshift_g: dict[str, float] = defaultdict(float)
    zone_baseline_oh: dict[str, float] = defaultdict(float)
    zone_greenshift_oh: dict[str, float] = defaultdict(float)
    zone_pairs: dict[str, int] = defaultdict(int)
    for p in pairs:
        b_zone = zone_of(p["baseline_region"])
        g_zone = zone_of(p["greenshift_region"])
        baseline_zones[b_zone] += 1
        greenshift_zones[g_zone] += 1
        # Attribute the pair's totals to the *baseline* zone so the
        # zone_savings table answers "for jobs whose source zone was X,
        # how much did GreenShift save?". That's the question a capacity
        # planner actually asks.
        zone_baseline_g[b_zone] += p["baseline_g"]
        zone_greenshift_g[b_zone] += p["greenshift_g"]
        zone_baseline_oh[b_zone] += p.get("baseline_overhead_g", 0.0) or 0.0
        zone_greenshift_oh[b_zone] += p.get("greenshift_overhead_g", 0.0) or 0.0
        zone_pairs[b_zone] += 1

    zone_savings: list[dict[str, Any]] = []
    for z, count in sorted(zone_pairs.items(), key=lambda kv: kv[1], reverse=True):
        b_g = zone_baseline_g[z]
        g_g = zone_greenshift_g[z]
        saved = b_g - g_g
        pct = (saved / b_g * 100.0) if b_g else 0.0
        # Switch overhead = the *extra* CO2 GreenShift burned over the LB's
        # constant-time route, per job. Almost always small (mg range) but
        # we track it so the dashboard can show the bad side.
        oh_delta = zone_greenshift_oh[z] - zone_baseline_oh[z]
        oh_per_job_mg = (oh_delta / count * 1000.0) if count else 0.0
        zone_savings.append({
            "zone": z,
            "pairs": count,
            "baseline_g": round(b_g, 1),
            "greenshift_g": round(g_g, 1),
            "saved_g": round(saved, 1),
            "saved_pct": round(pct, 1),
            "overhead_per_job_mg": round(oh_per_job_mg, 3),
            "overhead_delta_g": round(oh_delta, 4),
        })

    best_pair = max(pairs, key=lambda p: p["saved_g"])
    worst_pair = min(pairs, key=lambda p: p["saved_g"])

    # AUDIT_SPATIAL_VS_TEMPORAL: split the headline into the two levers
    # so the audience knows which one is doing the work. The audit
    # flagged that the demo was being sold as "carbon-aware temporal +
    # spatial" while in practice almost all savings come from spatial
    # routing (region pick), because /live is a single hourly snapshot.
    #
    # Classification (approximate but honest):
    #   pure_spatial   — different region, same hour: savings are pure region pick.
    #   pure_temporal  — same region, different hour: savings are pure time-shift.
    #   mixed          — both differ: split 50/50 between the two buckets.
    #   tied           — same region, same hour: GreenShift agreed with the LB.
    spatial_g = 0.0
    temporal_g = 0.0
    spatial_pairs = 0
    temporal_pairs = 0
    mixed_pairs = 0
    tied_pairs = 0
    for p in pairs:
        same_region = p["baseline_region"] == p["greenshift_region"]
        same_hour = (p.get("baseline_start") == p.get("greenshift_start"))
        s = p["saved_g"]
        if same_region and same_hour:
            tied_pairs += 1
        elif same_region:
            temporal_g += s
            temporal_pairs += 1
        elif same_hour:
            spatial_g += s
            spatial_pairs += 1
        else:
            spatial_g += s * 0.5
            temporal_g += s * 0.5
            mixed_pairs += 1
    spatial_pct_of_savings = (
        100.0 * spatial_g / saved_total if saved_total else 0.0
    )
    temporal_pct_of_savings = (
        100.0 * temporal_g / saved_total if saved_total else 0.0
    )

    return {
        "pairs_count": len(pairs),
        "baseline_total_g": round(baseline_total, 1),
        "greenshift_total_g": round(greenshift_total, 1),
        "saved_total_g": round(saved_total, 1),
        "saved_pct": round(saved_pct, 1),
        "baseline_avg_g": round(baseline_total / len(pairs), 1),
        "greenshift_avg_g": round(greenshift_total / len(pairs), 1),
        "baseline_regions": dict(baseline_regions.most_common(8)),
        "greenshift_regions": dict(greenshift_regions.most_common(8)),
        "baseline_zones": dict(baseline_zones.most_common()),
        "greenshift_zones": dict(greenshift_zones.most_common()),
        "zone_savings": zone_savings,
        # Spatial vs temporal split — see classification above.
        "spatial_savings_g":  round(spatial_g, 1),
        "temporal_savings_g": round(temporal_g, 1),
        "spatial_pct_of_savings":  round(spatial_pct_of_savings, 1),
        "temporal_pct_of_savings": round(temporal_pct_of_savings, 1),
        "spatial_pairs":  spatial_pairs,
        "temporal_pairs": temporal_pairs,
        "mixed_pairs":    mixed_pairs,
        "tied_pairs":     tied_pairs,
        "curtailment_hits": sum(1 for p in pairs if p["curtailment"]),
        "negative_price_hits": sum(1 for p in pairs if p["negative_price"]),
        "best_pair": {
            "base_id": best_pair["base_id"],
            "saved_g": round(best_pair["saved_g"], 1),
            "baseline_region": best_pair["baseline_region"],
            "greenshift_region": best_pair["greenshift_region"],
        },
        "worst_pair": {
            "base_id": worst_pair["base_id"],
            "saved_g": round(worst_pair["saved_g"], 1),
            "baseline_region": worst_pair["baseline_region"],
            "greenshift_region": worst_pair["greenshift_region"],
        },
        # Overhead ledger.
        "baseline_overhead_total_g": round(baseline_overhead_total, 4),
        "greenshift_overhead_total_g": round(greenshift_overhead_total, 4),
        "net_saved_total_g": round(net_saved_total, 2),
        "savings_to_overhead_ratio": round(ratio, 1),
        "pairs_with_overhead": len(instrumented) if instrumented else 0,
    }


def _timeline(pairs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Cumulative carbon series for the twin-line dashboard chart.

    Returns one entry per pair with running totals so the chart needs no
    further aggregation. Sorted oldest -> newest so cumulative makes sense.
    """
    asc = sorted(pairs, key=lambda p: p["decided_at"])
    cum_b = 0.0
    cum_g = 0.0
    out: list[dict[str, Any]] = []
    for i, p in enumerate(asc, start=1):
        cum_b += p["baseline_g"]
        cum_g += p["greenshift_g"]
        out.append({
            "n": i,
            "decided_at": p["decided_at"],
            "baseline_cum_g": round(cum_b, 1),
            "greenshift_cum_g": round(cum_g, 1),
            "saved_cum_g": round(cum_b - cum_g, 1),
        })
    return out


# --- LLM narration ----------------------------------------------------------


def _template_narration(agg: dict[str, Any]) -> dict[str, Any]:
    n = agg["pairs_count"]
    if n == 0:
        return {
            "headline": "No paired decisions yet — start the simulator.",
            "bullets": [],
            "provider": "template",
        }
    saved = agg["saved_total_g"]
    pct = agg["saved_pct"]
    headline = (
        f"GreenShift saved {saved:,.0f} gCO2 across {n} paired jobs "
        f"({pct:.1f}% vs the source-pin LB)."
    )
    bullets: list[str] = []
    if agg["greenshift_regions"]:
        top_gs = next(iter(agg["greenshift_regions"]))
        bullets.append(
            f"GreenShift routed most jobs to {top_gs}; baseline pinned them to "
            f"{next(iter(agg['baseline_regions']))} where carbon was higher."
        )
    if agg["curtailment_hits"]:
        bullets.append(
            f"Curtailment / high-renewable bonus fired on "
            f"{agg['curtailment_hits']} runs."
        )
    if agg["negative_price_hits"]:
        bullets.append(
            f"Negative wholesale price absorbed {agg['negative_price_hits']} "
            "executions at zero attributed carbon."
        )
    if agg.get("savings_to_overhead_ratio", 0) > 0:
        bullets.append(
            f"Net of overhead, {agg['net_saved_total_g']:,.0f} g delivered — savings "
            f"are {agg['savings_to_overhead_ratio']:.0f}× the carbon GreenShift "
            "spent deciding."
        )
    elif agg["best_pair"]:
        bp = agg["best_pair"]
        bullets.append(
            f"Best single delta: {bp['saved_g']:,.0f} g saved by routing "
            f"{bp['base_id']} from {bp['baseline_region']} to {bp['greenshift_region']}."
        )
    return {
        "headline": headline,
        "bullets": bullets[:3],
        "provider": "template",
    }


# --- saved-snapshot persistence --------------------------------------------
# A frozen LLM narration pinned to disk. Whenever the provider chain returns
# a real response we save it here; whenever the chain falls through to the
# deterministic template (e.g. all LLM keys paused), we serve the saved
# snapshot instead — same shape, just labelled so the dashboard can show
# "narrated by · openai (saved)". Lives next to the SQLite db so it shares
# the persisted volume in the docker setup.

def _saved_path() -> Path:
    """Resolve where the frozen narration lives. Co-located with the DB."""
    db_path = os.getenv("GREENSHIFT_DB", "greenshift.db")
    return Path(db_path).resolve().parent / "insights_saved.json"


def _save_narration(narration: dict[str, Any]) -> None:
    """Persist a fresh LLM narration so it survives provider downtime."""
    try:
        path = _saved_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "saved_at": datetime.now(timezone.utc).isoformat(),
            "narration": narration,
        }
        path.write_text(json.dumps(payload, indent=2))
    except OSError as exc:
        log.warning("could not persist saved insights: %s", exc)


def _load_saved_narration() -> dict[str, Any] | None:
    """Return the most recent persisted LLM narration, or None if missing."""
    path = _saved_path()
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("saved insights unreadable (%s): %s", path, exc)
        return None
    narration = payload.get("narration")
    if not isinstance(narration, dict):
        return None
    saved_at = payload.get("saved_at")
    base_provider = narration.get("provider", "unknown")
    # Tag the provider so the dashboard can surface "this is the saved
    # snapshot, not a live call" without changing its render code.
    return {
        **narration,
        "provider": f"{base_provider} (saved)",
        "saved_at": saved_at,
    }


def _validate_llm(data: dict[str, Any]) -> dict[str, Any] | None:
    headline = data.get("headline")
    bullets = data.get("bullets", [])
    if not isinstance(headline, str) or not headline.strip():
        return None
    if not isinstance(bullets, list):
        return None
    cleaned = [str(b).strip() for b in bullets if isinstance(b, (str, int, float)) and str(b).strip()]
    return {"headline": headline.strip(), "bullets": cleaned[:3]}


async def _narrate(agg: dict[str, Any], pairs: list[dict[str, Any]]) -> dict[str, Any]:
    if agg["pairs_count"] == 0:
        return _template_narration(agg)

    payload = {
        "summary": agg,
        "recent_pairs": [
            {
                "saved_g": round(p["saved_g"], 1),
                "baseline_region": p["baseline_region"],
                "greenshift_region": p["greenshift_region"],
                "curtailment": p["curtailment"],
                "negative_price": p["negative_price"],
            }
            for p in pairs[:_MAX_PAIRS_TO_LLM]
        ],
    }

    try:
        result = await agent.complete_json(SYSTEM_PROMPT, json.dumps(payload, default=str))
    except Exception as exc:  # noqa: BLE001
        log.warning("insights LLM call raised: %s", exc)
        result = None

    if result is not None:
        data, provider = result
        validated = _validate_llm(data)
        if validated is not None:
            narration = {**validated, "provider": provider}
            # Persist so future requests can reuse this even if every
            # LLM provider is later paused or fails.
            _save_narration(narration)
            return narration
        log.info("insights LLM response malformed; falling back to template")

    # No live LLM available. Prefer the most recent saved LLM snapshot
    # over the deterministic template — same shape, but real prose from
    # the last successful call.
    saved = _load_saved_narration()
    if saved is not None:
        return saved
    return _template_narration(agg)


# --- public entrypoints -----------------------------------------------------


async def snapshot(hours: int = _RECENT_WINDOW_HOURS) -> dict[str, Any]:
    decisions = await _recent_decisions(hours)
    pairs = _pair(decisions)
    agg = _aggregate(pairs)
    timeline = _timeline(pairs)
    narration = await _narrate(agg, pairs)
    return {
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "window_hours": hours,
        "summary": agg,
        "narration": narration,
        "timeline": timeline,
        "pairs": pairs[:50],
    }


async def pairs_only(hours: int = _RECENT_WINDOW_HOURS, limit: int = 50) -> dict[str, Any]:
    """Cheaper path that skips the LLM call — used for the live stream panel."""
    decisions = await _recent_decisions(hours)
    pairs = _pair(decisions)
    return {
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "summary": _aggregate(pairs),
        "timeline": _timeline(pairs),
        "pairs": pairs[:limit],
    }
