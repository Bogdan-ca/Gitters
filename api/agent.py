"""Explanation agent.

Given the optimizer's structured trace as JSON, produce a 2–3 sentence
``explanation`` and up to 3 ``rejected_alternatives``. The LLM has NO
scheduling authority — it narrates a decision already made.

Fallback: if the LLM is unavailable or returns malformed JSON, render a
deterministic templated explanation.
"""
from __future__ import annotations

import json
import os

from api.contracts import CandidateResult, JobManifest, RejectedAlternative


def _build_payload(
    job: JobManifest,
    best: CandidateResult,
    trace: list[CandidateResult],
) -> dict:
    alternatives = sorted(
        [r for r in trace if r is not best],
        key=lambda r: r.total_g,
        reverse=True,
    )[:3]

    def _slot_dict(r: CandidateResult) -> dict:
        return {
            "region": r.slot.region,
            "start_time": r.slot.start_time.isoformat(),
            "fossil_pct": round(r.slot.fossil_pct, 1),
            "curtailment_mwh": round(r.slot.curtailment_mwh, 2),
            "curtailment_active": r.curtailment_active,
            "execution_g": round(r.execution_g, 1),
            "transfer_g": round(r.transfer_g, 1),
            "coldstart_g": round(r.coldstart_g, 1),
            "total_g": round(r.total_g, 1),
            "naive_g": round(r.naive_g, 1),
        }

    return {
        "job": {
            "job_id": job.job_id,
            "source_region": job.source_region,
            "data_size_gb": job.data_size_gb,
            "estimated_kwh": job.estimated_kwh,
            "priority": job.priority,
            "deadline": job.deadline.isoformat(),
        },
        "chosen": _slot_dict(best),
        "alternatives": [_slot_dict(r) for r in alternatives],
    }

SYSTEM_PROMPT = """You are GreenShift's explanation engine. You receive a \
carbon-cost trace produced by a deterministic optimizer and your only job \
is to narrate what the optimizer already decided.

## Domain vocabulary
- carbonIntensity (gCO2/kWh): how dirty the grid is right now.
- fossil_pct: percentage of generation from coal/gas. Above 20% the \
optimizer switches from grid-average to a higher marginal estimate (490 \
gCO2/kWh for gas on the margin).
- execution_g: emissions from running the compute workload.
- transfer_g: emissions from moving data across regions (0.06 kWh/GB).
- coldstart_g: fixed penalty for spinning up new capacity (0.01 kWh).
- curtailment_mwh > 0: surplus renewable energy that would otherwise be \
wasted — the optimizer applies a bonus discount when this is active.

## Hard rules (never break these)
1. You did NOT choose the winning slot. The optimizer did. Never say "I chose".
2. Use ONLY the numbers, regions, and times present in the JSON you receive.
3. Do not invent intensities, savings, regions, or percentages.
4. Never mention confidence, probability, or uncertainty.
5. Be specific: name the region, quote the carbon figure, state the reason.

## Output format — respond with ONLY this JSON, nothing else
{
  "explanation": "<2-3 sentences. Name the winning region. Quote its total \
gCO2. Explain the dominant reason it won (low fossil mix, curtailment \
bonus, low transfer cost). Be concrete and vivid.>",
  "rejected_alternatives": [
    {
      "option": "<short label, e.g. 'Run now in Germany'>",
      "carbon_g": <float>,
      "reason": "<one sentence. Name the specific cost driver that made \
this option worse: high fossil %, no curtailment, high transfer cost, etc.>"
    }
  ]
}

Produce at most 3 rejected_alternatives. Order them worst-first (highest \
carbon_g first). If fewer than 3 alternatives exist, return only those \
available."""


def _template_explanation(
    best: CandidateResult, trace: list[CandidateResult]
) -> tuple[str, list[RejectedAlternative]]:
    b = best.slot
    curtailment_note = (
        f" Curtailment bonus applied — {b.curtailment_mwh:.0f} MWh of surplus"
        " renewable energy absorbed."
        if best.curtailment_active
        else ""
    )
    fossil_note = (
        f" Grid is {b.fossil_pct:.0f}% fossil-free,"
        if b.fossil_pct < 20
        else f" Grid runs {b.fossil_pct:.0f}% fossil,"
    )
    text = (
        f"{b.region} selected with {best.total_g:.0f} gCO2 total"
        f" (execution {best.execution_g:.0f} g,"
        f" transfer {best.transfer_g:.0f} g,"
        f" cold-start {best.coldstart_g:.0f} g).{fossil_note}"
        f" keeping marginal intensity low.{curtailment_note}"
    )
    others = sorted(
        [r for r in trace if r is not best],
        key=lambda r: r.total_g,
        reverse=True,
    )[:3]
    rejected = [
        RejectedAlternative(
            option=f"Run now in {r.slot.region}",
            carbon_g=r.total_g,
            reason=(
                f"{r.total_g - best.total_g:+.0f} gCO2 vs winner"
                f" — {r.slot.fossil_pct:.0f}% fossil mix"
                + (" with no curtailment bonus" if not r.curtailment_active else "")
            ),
        )
        for r in others
    ]
    return text, rejected


def _parse_response(raw: str, best: CandidateResult, trace: list[CandidateResult]) -> tuple[str, list[RejectedAlternative]]:
    data = json.loads(raw)
    explanation = str(data["explanation"])
    rejected = [
        RejectedAlternative(
            option=str(a["option"]),
            carbon_g=float(a["carbon_g"]),
            reason=str(a["reason"]),
        )
        for a in data.get("rejected_alternatives", [])
    ]
    return explanation, rejected


async def explain(
    job: JobManifest,
    best: CandidateResult,
    trace: list[CandidateResult],
) -> tuple[str, list[RejectedAlternative]]:
    """Return ``(explanation, rejected_alternatives)``."""
    if not os.getenv("OPENAI_API_KEY"):
        return _template_explanation(best, trace)

    from openai import AsyncOpenAI
    client = AsyncOpenAI()
    payload = json.dumps(_build_payload(job, best, trace))

    for attempt in range(2):
        try:
            resp = await client.chat.completions.create(
                model=os.getenv("OPENAI_MODEL", "gpt-4o-mini"),
                response_format={"type": "json_object"},
                messages=[
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": payload},
                ],
                timeout=15,
            )
            return _parse_response(resp.choices[0].message.content, best, trace)
        except Exception:
            if attempt == 1:
                return _template_explanation(best, trace)
