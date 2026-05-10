"""Tool-using planning agent.

The /agent/plan endpoint hands a batch of jobs to an LLM and asks it to
produce assignments. Unlike ``api/agent.py`` (the explainer), this module
gives the LLM *tools*: it can list zones, fetch a forecast for a specific
zone, ask the deterministic optimizer for a reference choice, and score
its own draft plan before submitting. The only terminal action is
``submit`` — every other action is interrogating the world.

Why not native function-calling APIs?
  Each provider in the GreenShift fallback chain (Gemini, Groq, Cerebras,
  Mistral, OpenRouter, Cloudflare AI, Cohere, OpenAI) ships a slightly
  different tool-calling schema. Threading eight providers through one
  interface is ~400 lines and a maintenance hazard. Instead the loop
  here is text-JSON: we tell the model "respond with one of {action: ...}"
  and parse what comes back. ``api.agent.complete_json`` already walks
  the provider chain with ``response_format=json_object``, so every
  provider returns parseable JSON without any per-vendor branching.

Honest scoring is enforced by the harness, not this module: we hand back
the agent's submitted assignments, and the caller scores them with
``sandbox.score_plan`` (same scorer the optimizer uses).
"""
from __future__ import annotations

import json
import logging
from typing import Any

from api import agent as agent_module
from api import sandbox
from api.contracts import JobManifest

log = logging.getLogger("greenshift.agent_planner")

MAX_ITERATIONS = 12
MAX_TOOL_RESULT_CHARS = 4000  # truncate forecasts so the prompt doesn't balloon
MAX_TRANSCRIPT_CHARS = 24000  # full conversation cap

SYSTEM_PROMPT = """You are GreenShift's planning agent. You receive a batch of \
compute jobs and must propose a placement (region + start_time) for each one \
that minimizes total grams of CO2 across the batch.

You can only act through tools. Each turn, respond with ONE JSON object:

  {"thought": "<short reasoning>", "action": "<tool_name>", "args": {<args>}}

Available tools:

  list_zones                          — returns the regions present in the world
    args: {}

  get_forecast                        — fetch hydrated grid state for one zone
    args: {"zone": "<region code>", "hours": <int, max 48>}
    returns hour-by-hour: intensity_g_per_kwh, fossil_pct, wind/solar/total MW,
    day_ahead_price, is_negative_price, is_low_price, curtailment_mwh.

  what_would_optimizer_do             — what the deterministic optimizer would pick for one job
    args: {"job_id": "<id>"}
    returns a single (region, start_time, total_g) — your reference baseline.

  optimizer_baseline                  — optimizer's choice for ALL jobs in one call
    args: {}
    returns total_g + per_job [{job_id, region, start_time, total_g}, ...].
    USE THIS FIRST in batch settings. It costs one turn instead of N.

  score_plan                          — DRAFT score; does not submit
    args: {"assignments": [{"job_id": "<id>", "region": "<code>", "start_time": "<ISO>"}, ...]}
    returns total_g, per-job breakdown, errors, unassigned. Call this to
    sanity-check before submitting.

  submit                              — terminal: lock in the plan
    args: {"assignments": [{"job_id": "...", "region": "...", "start_time": "..."}, ...],
           "rationale": "<one-sentence why this batch beats the optimizer>"}

## Suggested workflow

1. Call ``optimizer_baseline`` first. That gives you the per-job (region,
   start_time, total_g) the deterministic optimizer would pick. Treat this
   as your floor — your submitted plan must be at least as good.
2. If you want to try to beat it, call ``get_forecast`` on the regions the
   optimizer picked plus 1-2 alternates. Look for:
     - lower fossil_pct or wind+solar > 50% of total_generation_mw
     - is_negative_price true (generators paying consumers — strongest signal)
     - is_low_price true (cheap renewable hour)
3. Build candidate assignments and call ``score_plan`` to verify they beat
   the baseline. Iterate at most 1-2 times.
4. Call ``submit`` with your final assignments and a one-sentence rationale.

## Hard rules

- Cross-region transfer adds cost (data_size_gb * 0.06 kWh/GB * intensity),
  so prefer slots in the source_region when carbon is comparable.
- Slot must be at or before the job's deadline.
- start_time must be EXACTLY an ISO string returned by get_forecast — do not
  invent times. Region must be in the job's allowed_regions.
- If you're unsure, copy the optimizer baseline. A tie is strictly better than
  exhausting your turns and being auto-disqualified.

## Output rules

- Respond with ONLY the JSON object — no markdown, no prose around it.
- One action per turn. To investigate further, take the next turn.
- Never repeat a tool call you already issued with identical args.
- You have at most {max_iterations} turns. Submit before then or you're auto-disqualified."""


def _job_brief(jobs: list[JobManifest]) -> list[dict[str, Any]]:
    """Compact job summary the agent sees on every turn."""
    out: list[dict[str, Any]] = []
    for j in jobs:
        out.append({
            "job_id": j.job_id,
            "estimated_kwh": j.estimated_kwh,
            "data_size_gb": j.data_size_gb,
            "source_region": j.source_region,
            "allowed_regions": j.allowed_regions,
            "deadline": j.deadline.isoformat(),
            "priority": j.priority,
            "team": j.team,
        })
    return out


def _truncate(payload: Any) -> str:
    s = json.dumps(payload, default=str)
    if len(s) <= MAX_TOOL_RESULT_CHARS:
        return s
    return s[: MAX_TOOL_RESULT_CHARS] + "...[truncated]"


def _execute_tool(
    world: sandbox.SandboxWorld,
    action: str,
    args: dict[str, Any],
) -> dict[str, Any]:
    """Dispatch a parsed tool call to the sandbox. Pure function — no I/O."""
    if action == "list_zones":
        return {"zones": sandbox.list_zones(world)}
    if action == "get_forecast":
        zone = args.get("zone", "")
        hours = args.get("hours", 24)
        return sandbox.get_forecast(world, zone, hours)
    if action == "what_would_optimizer_do":
        job_id = args.get("job_id", "")
        job = next((j for j in world.jobs if j.job_id == job_id), None)
        if job is None:
            return {"error": f"unknown job_id {job_id!r}"}
        return sandbox.what_would_optimizer_do(world, job)
    if action == "optimizer_baseline":
        return sandbox.optimizer_plan(world)
    if action == "score_plan":
        assignments = args.get("assignments", [])
        return sandbox.score_plan(world, assignments)
    return {"error": f"unknown action {action!r}"}


def _format_user_turn(
    world: sandbox.SandboxWorld,
    transcript: list[dict[str, Any]],
    turns_remaining: int,
) -> str:
    """Re-serialize the running conversation as a single user payload.

    The provider chain in ``api.agent`` is single-turn (one user message,
    one assistant reply), so we simulate multi-turn by re-sending the full
    transcript every iteration. Cheaper than maintaining eight per-vendor
    multi-turn integrations.
    """
    payload = {
        "now": world.now_floor.isoformat(),
        "horizon_max": world.max_deadline.isoformat(),
        "regions_in_world": sandbox.list_zones(world),
        "jobs": _job_brief(world.jobs),
        "history": transcript,
        "turns_remaining": turns_remaining,
        "instruction": "Respond with the next JSON action. Submit when ready.",
    }
    s = json.dumps(payload, default=str)
    if len(s) > MAX_TRANSCRIPT_CHARS and len(transcript) > 2:
        # Keep first turn (often a list_zones / forecast) plus the last few.
        payload["history"] = [transcript[0], {"summary": f"[{len(transcript)-3} earlier turns elided]"}, *transcript[-2:]]
        s = json.dumps(payload, default=str)
    return s


def _parse_action(data: Any) -> tuple[str, dict[str, Any]] | None:
    if not isinstance(data, dict):
        return None
    action = data.get("action")
    args = data.get("args", {})
    if not isinstance(action, str) or not action:
        return None
    if not isinstance(args, dict):
        args = {}
    return action, args


# --- public entrypoint ------------------------------------------------------


async def plan(world: sandbox.SandboxWorld) -> dict[str, Any]:
    """Run the planning loop. Returns a structured trace + the final plan.

    Output schema:
      status              — "submitted" | "exhausted" | "no_provider" | "malformed"
      iterations          — number of LLM turns consumed
      provider            — which provider answered (None if the chain failed)
      tool_calls          — list of {action, args, result} the agent ran
      assignments         — final {job_id, region, start_time} list (empty on failure)
      rationale           — agent's submitted rationale (empty on failure)
    """
    system_prompt = SYSTEM_PROMPT.replace("{max_iterations}", str(MAX_ITERATIONS))
    transcript: list[dict[str, Any]] = []
    last_provider: str | None = None
    status = "exhausted"
    submitted_assignments: list[dict[str, Any]] = []
    submitted_rationale = ""

    for turn in range(MAX_ITERATIONS):
        turns_remaining = MAX_ITERATIONS - turn
        user_payload = _format_user_turn(world, transcript, turns_remaining)
        result = await agent_module.complete_json(system_prompt, user_payload)
        if result is None:
            status = "no_provider"
            break
        data, provider = result
        last_provider = provider
        parsed = _parse_action(data)
        if parsed is None:
            transcript.append({
                "turn": turn,
                "model_response": data,
                "tool_result": {"error": "malformed action — expected {action, args}"},
            })
            continue
        action, args = parsed

        if action == "submit":
            assignments = args.get("assignments", [])
            rationale = args.get("rationale", "")
            if isinstance(assignments, list):
                submitted_assignments = assignments
            if isinstance(rationale, str):
                submitted_rationale = rationale
            transcript.append({
                "turn": turn,
                "thought": data.get("thought", ""),
                "action": "submit",
                "args_summary": {"assignments_count": len(submitted_assignments)},
            })
            status = "submitted"
            break

        tool_result = _execute_tool(world, action, args)
        # Avoid a giant forecast blowing up the next user payload — render
        # large results as a string rather than re-embedding the dict.
        serialized = json.dumps(tool_result, default=str)
        recorded: Any
        if len(serialized) > MAX_TOOL_RESULT_CHARS:
            recorded = serialized[: MAX_TOOL_RESULT_CHARS] + "...[truncated]"
        else:
            recorded = tool_result
        transcript.append({
            "turn": turn,
            "thought": data.get("thought", ""),
            "action": action,
            "args": args,
            "tool_result": recorded,
        })

    return {
        "status": status,
        "iterations": len(transcript),
        "provider": last_provider,
        "tool_calls": transcript,
        "assignments": submitted_assignments,
        "rationale": submitted_rationale,
    }
