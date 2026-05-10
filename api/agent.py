"""Explanation agent.

Given the optimizer's structured trace as JSON, produce a 2-3 sentence
``explanation`` and up to 3 ``rejected_alternatives``. The LLM has NO
scheduling authority — it narrates a decision already made.

Provider fallback chain (first one with credentials wins; on failure or
malformed JSON, fall through to the next):

  1. Gemini            (GEMINI_API_KEY)
  2. Groq              (GROQ_API_KEY)
  3. Cerebras          (CEREBRAS_API_KEY)
  4. Mistral           (MISTRAL_API_KEY)
  5. OpenRouter        (OPENROUTER_API_KEY)
  6. Cloudflare AI     (CLOUDFLARE_AI_TOKEN + CLOUDFLARE_ACCOUNT_ID)
  7. Cohere            (COHERE_API_KEY)
  8. OpenAI            (OPENAI_API_KEY)
  9. Templated fallback (deterministic, always works)
"""
from __future__ import annotations

import json
import logging
import os
from typing import Any, Awaitable, Callable

from api.contracts import CandidateResult, JobManifest, RejectedAlternative

log = logging.getLogger("greenshift.agent")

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
- is_negative_price: day-ahead price <= 0, meaning producers pay consumers \
to absorb excess renewable generation — strongest signal for curtailment.
- weather_narrative: human-readable summary of local wind/solar conditions.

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
bonus, negative price signal, low transfer cost). Be concrete and vivid.>",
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

_MAX_TRACE_FOR_LLM = 12
_MAX_REJECTED = 3


# --- payload construction ---------------------------------------------------


def _slot_payload(r: CandidateResult) -> dict[str, Any]:
    slot = r.slot
    out: dict[str, Any] = {
        "region": slot.region,
        "start_time": slot.start_time.isoformat(),
        "intensity_g_per_kwh": slot.intensity_g_per_kwh,
        "fossil_pct": slot.fossil_pct,
        "execution_g": round(r.execution_g, 1),
        "transfer_g": round(r.transfer_g, 1),
        "coldstart_g": round(r.coldstart_g, 1),
        "total_g": round(r.total_g, 1),
        "naive_g": round(r.naive_g, 1),
        "curtailment_mwh": round(slot.curtailment_mwh, 2),
        "curtailment_active": r.curtailment_active,
    }
    if hasattr(slot, "is_negative_price"):
        out["is_negative_price"] = slot.is_negative_price
    if hasattr(slot, "day_ahead_price_eur_per_mwh"):
        out["day_ahead_price_eur_per_mwh"] = slot.day_ahead_price_eur_per_mwh
    if hasattr(slot, "weather_narrative") and slot.weather_narrative:
        out["weather_narrative"] = slot.weather_narrative
    if hasattr(slot, "gb_intensity_index") and slot.gb_intensity_index:
        out["gb_intensity_index"] = slot.gb_intensity_index
    if hasattr(slot, "gpu_provider") and slot.gpu_provider:
        out["gpu_provider"] = slot.gpu_provider
    if hasattr(slot, "gpu_spot_price_usd_per_hour") and slot.gpu_spot_price_usd_per_hour is not None:
        out["gpu_spot_price_usd_per_hour"] = slot.gpu_spot_price_usd_per_hour
    return out


def _build_user_payload(
    job: JobManifest,
    best: CandidateResult,
    trace: list[CandidateResult],
) -> str:
    others = [r for r in trace if r is not best]
    others.sort(key=lambda r: r.total_g)
    truncated = [best] + others[: _MAX_TRACE_FOR_LLM - 1]

    payload = {
        "job": {
            "job_id": job.job_id,
            "deadline": job.deadline.isoformat(),
            "estimated_kwh": job.estimated_kwh,
            "data_size_gb": job.data_size_gb,
            "source_region": job.source_region,
            "allowed_regions": job.allowed_regions,
            "mode": job.mode,
        },
        "best": _slot_payload(best),
        "candidates": [_slot_payload(r) for r in truncated],
    }
    return json.dumps(payload, default=str)


# --- response validation ----------------------------------------------------


def _validate_response(
    data: Any,
) -> tuple[str, list[RejectedAlternative]] | None:
    if not isinstance(data, dict):
        return None
    explanation = data.get("explanation")
    if not isinstance(explanation, str) or not explanation.strip():
        return None
    raw_rejected = data.get("rejected_alternatives", [])
    if not isinstance(raw_rejected, list):
        return None
    rejected: list[RejectedAlternative] = []
    for item in raw_rejected[:_MAX_REJECTED]:
        if not isinstance(item, dict):
            continue
        try:
            option = str(item.get("option", "")).strip()
            reason = str(item.get("reason", "")).strip()
            carbon_g = float(item.get("carbon_g", 0))
        except (TypeError, ValueError):
            continue
        if not option or not reason:
            continue
        rejected.append(
            RejectedAlternative(option=option, carbon_g=carbon_g, reason=reason)
        )
    return explanation.strip(), rejected


def _parse_json_text(text: str) -> dict | None:
    """Best-effort parse of a model's text response into JSON."""
    if not text:
        return None
    text = text.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
        text = text.strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end == -1 or end <= start:
            return None
        try:
            data = json.loads(text[start : end + 1])
        except json.JSONDecodeError:
            return None
    return data if isinstance(data, dict) else None


# --- providers --------------------------------------------------------------


async def _try_gemini(user_payload: str, system_prompt: str = SYSTEM_PROMPT) -> dict | None:
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        return None
    try:
        try:
            import google.generativeai as genai  # type: ignore
        except ImportError:
            log.info("gemini SDK not installed; skipping")
            return None
        model_name = os.getenv("GEMINI_MODEL", "gemini-2.5-flash-lite")
        genai.configure(api_key=api_key)
        model = genai.GenerativeModel(
            model_name, system_instruction=system_prompt
        )
        response = await model.generate_content_async(
            user_payload,
            generation_config={"response_mime_type": "application/json"},
        )
        text = getattr(response, "text", None) or ""
        return _parse_json_text(text)
    except Exception as exc:
        log.warning("gemini provider failed: %s", exc)
        return None


async def _try_groq(user_payload: str, system_prompt: str = SYSTEM_PROMPT) -> dict | None:
    api_key = os.getenv("GROQ_API_KEY")
    if not api_key:
        return None
    return await _openai_compatible(
        provider="groq",
        api_key=api_key,
        base_url="https://api.groq.com/openai/v1",
        model=os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile"),
        user_payload=user_payload,
        system_prompt=system_prompt,
    )


async def _try_cerebras(user_payload: str, system_prompt: str = SYSTEM_PROMPT) -> dict | None:
    api_key = os.getenv("CEREBRAS_API_KEY")
    if not api_key:
        return None
    return await _openai_compatible(
        provider="cerebras",
        api_key=api_key,
        base_url="https://api.cerebras.ai/v1",
        model=os.getenv("CEREBRAS_MODEL", "llama3.1-70b"),
        user_payload=user_payload,
        system_prompt=system_prompt,
    )


async def _try_mistral(user_payload: str, system_prompt: str = SYSTEM_PROMPT) -> dict | None:
    api_key = os.getenv("MISTRAL_API_KEY")
    if not api_key:
        return None
    try:
        try:
            from mistralai import Mistral  # type: ignore
        except ImportError:
            log.info("mistralai SDK not installed; skipping")
            return None
        model_name = os.getenv("MISTRAL_MODEL", "mistral-large-latest")
        client = Mistral(api_key=api_key)
        resp = await client.chat.complete_async(
            model=model_name,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_payload},
            ],
            response_format={"type": "json_object"},
        )
        choices = getattr(resp, "choices", None) or []
        if not choices:
            return None
        message = getattr(choices[0], "message", None)
        text = getattr(message, "content", None) if message else None
        if isinstance(text, list):
            text = "".join(
                getattr(p, "text", "") if not isinstance(p, str) else p
                for p in text
            )
        return _parse_json_text(text or "")
    except Exception as exc:
        log.warning("mistral provider failed: %s", exc)
        return None


async def _try_openrouter(user_payload: str, system_prompt: str = SYSTEM_PROMPT) -> dict | None:
    api_key = os.getenv("OPENROUTER_API_KEY")
    if not api_key:
        return None
    return await _openai_compatible(
        provider="openrouter",
        api_key=api_key,
        base_url="https://openrouter.ai/api/v1",
        model=os.getenv(
            "OPENROUTER_MODEL", "meta-llama/llama-3.3-70b-instruct:free"
        ),
        user_payload=user_payload,
        system_prompt=system_prompt,
    )


async def _try_cloudflare(user_payload: str, system_prompt: str = SYSTEM_PROMPT) -> dict | None:
    token = os.getenv("CLOUDFLARE_AI_TOKEN")
    account = os.getenv("CLOUDFLARE_ACCOUNT_ID")
    if not token or not account:
        return None
    try:
        try:
            import httpx  # type: ignore
        except ImportError:
            log.info("httpx not installed; skipping cloudflare")
            return None
        model = os.getenv(
            "CLOUDFLARE_AI_MODEL",
            "@cf/meta/llama-3.3-70b-instruct-fp8-fast",
        )
        url = (
            f"https://api.cloudflare.com/client/v4/accounts/{account}"
            f"/ai/run/{model}"
        )
        body = {
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_payload},
            ]
        }
        async with httpx.AsyncClient(timeout=30.0) as client:
            r = await client.post(
                url,
                headers={"Authorization": f"Bearer {token}"},
                json=body,
            )
            r.raise_for_status()
            data = r.json()
        text = (data.get("result") or {}).get("response") or ""
        return _parse_json_text(text)
    except Exception as exc:
        log.warning("cloudflare provider failed: %s", exc)
        return None


async def _try_cohere(user_payload: str, system_prompt: str = SYSTEM_PROMPT) -> dict | None:
    api_key = os.getenv("COHERE_API_KEY")
    if not api_key:
        return None
    try:
        try:
            import cohere  # type: ignore
        except ImportError:
            log.info("cohere SDK not installed; skipping")
            return None
        model_name = os.getenv("COHERE_MODEL", "command-r-plus")
        client = cohere.AsyncClientV2(api_key=api_key)
        resp = await client.chat(
            model=model_name,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_payload},
            ],
            response_format={"type": "json_object"},
        )
        text = ""
        message = getattr(resp, "message", None)
        if message is not None:
            content = getattr(message, "content", None)
            if isinstance(content, list):
                parts = []
                for part in content:
                    t = getattr(part, "text", None)
                    if t:
                        parts.append(t)
                text = "".join(parts)
            elif isinstance(content, str):
                text = content
        return _parse_json_text(text)
    except Exception as exc:
        log.warning("cohere provider failed: %s", exc)
        return None


async def _try_openai(user_payload: str, system_prompt: str = SYSTEM_PROMPT) -> dict | None:
    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        return None
    return await _openai_compatible(
        provider="openai",
        api_key=api_key,
        base_url=None,
        model=os.getenv("OPENAI_MODEL", "gpt-4o-mini"),
        user_payload=user_payload,
        system_prompt=system_prompt,
    )


async def _openai_compatible(
    *,
    provider: str,
    api_key: str,
    base_url: str | None,
    model: str,
    user_payload: str,
    system_prompt: str = SYSTEM_PROMPT,
) -> dict | None:
    """Shared implementation for any OpenAI-compatible chat endpoint."""
    try:
        try:
            from openai import AsyncOpenAI  # type: ignore
        except ImportError:
            log.info("openai SDK not installed; skipping %s", provider)
            return None
        kwargs: dict[str, Any] = {"api_key": api_key}
        if base_url:
            kwargs["base_url"] = base_url
        client = AsyncOpenAI(**kwargs)
        resp = await client.chat.completions.create(
            model=model,
            response_format={"type": "json_object"},
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_payload},
            ],
        )
        choices = getattr(resp, "choices", None) or []
        if not choices:
            return None
        message = choices[0].message
        text = getattr(message, "content", None) or ""
        return _parse_json_text(text)
    except Exception as exc:
        log.warning("%s provider failed: %s", provider, exc)
        return None


# --- templated fallback (last resort) ---------------------------------------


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


# --- public entrypoint ------------------------------------------------------


_PROVIDERS: list[tuple[str, Callable[[str], Awaitable[dict | None]]]] = [
    ("gemini", _try_gemini),
    ("groq", _try_groq),
    ("cerebras", _try_cerebras),
    ("mistral", _try_mistral),
    ("openrouter", _try_openrouter),
    ("cloudflare", _try_cloudflare),
    ("cohere", _try_cohere),
    ("openai", _try_openai),
]


async def explain(
    job: JobManifest,
    best: CandidateResult,
    trace: list[CandidateResult],
) -> tuple[str, list[RejectedAlternative]]:
    """Return ``(explanation, rejected_alternatives)``.

    Walks the provider chain in order, taking the first one that returns a
    well-formed JSON response. Falls back to a deterministic template if
    every provider misses.

    Set ``GREENSHIFT_DISABLE_LLM=1`` to short-circuit the chain entirely —
    used by the boot-time seed script so the demo doesn't burn API quota
    generating per-row narration during container startup.
    """
    if os.getenv("GREENSHIFT_DISABLE_LLM"):
        return _template_explanation(best, trace)

    user_payload = _build_user_payload(job, best, trace)

    for name, fn in _PROVIDERS:
        try:
            data = await fn(user_payload)
        except Exception as exc:
            log.warning("%s provider raised unexpectedly: %s", name, exc)
            continue
        if data is None:
            continue
        validated = _validate_response(data)
        if validated is None:
            log.info("%s returned malformed JSON; trying next provider", name)
            continue
        log.info("explanation served by %s", name)
        return validated

    return _template_explanation(best, trace)


async def complete_json(
    system_prompt: str, user_payload: str
) -> tuple[dict, str] | None:
    """Generic JSON completion that walks the provider chain.

    Returns ``(data, provider_name)`` from the first provider that returns
    parseable JSON, or ``None`` if every provider fails. Used by callers
    (e.g. ``api.insights``) that need an LLM response with a custom system
    prompt — ``explain`` reserves the chain for the decision-explanation
    schema, this is the catch-all entrypoint for everything else.
    """
    for name, fn in _PROVIDERS:
        try:
            data = await fn(user_payload, system_prompt)
        except Exception as exc:  # noqa: BLE001
            log.warning("%s provider raised unexpectedly: %s", name, exc)
            continue
        if isinstance(data, dict):
            log.info("complete_json served by %s", name)
            return data, name
    return None
