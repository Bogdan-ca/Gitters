"""Explanation agent.

Given the optimizer's structured trace as JSON, produce a 2–3 sentence
``explanation`` and up to 3 ``rejected_alternatives``. The LLM has NO
scheduling authority — it narrates a decision already made.

Fallback: if the LLM is unavailable or returns malformed JSON, render a
deterministic templated explanation.
"""
from __future__ import annotations

import os

from api.contracts import CandidateResult, JobManifest, RejectedAlternative

SYSTEM_PROMPT = """You are GreenShift's explanation agent. You receive a
trace of carbon-cost calculations for candidate (region, time) slots and
the chosen slot. Your job: produce a 2–3 sentence explanation and up to
3 rejected alternatives.

Hard rules:
- You never decide which slot was chosen. The trace is ground truth.
- Use ONLY numbers, regions, and timestamps from the trace.
- Do not invent regions, intensities, or savings.
- Output JSON: {"explanation": str, "rejected_alternatives": [...]}.
"""


def _template_explanation(
    best: CandidateResult, trace: list[CandidateResult]
) -> tuple[str, list[RejectedAlternative]]:
    others = [r for r in trace if r is not best][:3]
    text = (
        f"Selected {best.slot.region} at {best.slot.start_time.isoformat()} "
        f"with total {best.total_g:.0f} gCO2."
    )
    rejected = [
        RejectedAlternative(
            option=f"{r.slot.region} @ {r.slot.start_time.isoformat()}",
            carbon_g=r.total_g,
            reason=f"{r.total_g - best.total_g:+.0f} gCO2 vs best",
        )
        for r in others
    ]
    return text, rejected


async def explain(
    job: JobManifest,
    best: CandidateResult,
    trace: list[CandidateResult],
) -> tuple[str, list[RejectedAlternative]]:
    """Return ``(explanation, rejected_alternatives)``."""
    if not os.getenv("OPENAI_API_KEY"):
        return _template_explanation(best, trace)

    # TODO: real call.
    #   from openai import AsyncOpenAI
    #   client = AsyncOpenAI()
    #   resp = await client.chat.completions.create(
    #       model=os.getenv("OPENAI_MODEL", "gpt-4o-mini"),
    #       response_format={"type": "json_object"},
    #       messages=[
    #           {"role": "system", "content": SYSTEM_PROMPT},
    #           {"role": "user",   "content": json.dumps({...})},
    #       ],
    #   )
    # Parse against {explanation: str, rejected_alternatives: [...]} schema.
    # Retry once on malformed; fall back to _template_explanation.
    return _template_explanation(best, trace)
