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
        "total_g": r.total_g,
        "naive_g": r.naive_g,
        "is_negative_price": slot.is_negative_price,
        "day_ahead_price_eur_per_mwh": slot.day_ahead_price_eur_per_mwh,
    }
    if slot.weather_narrative:
        out["weather_narrative"] = slot.weather_narrative
    if slot.gb_intensity_index:
        out["gb_intensity_index"] = slot.gb_intensity_index
    if slot.gpu_provider:
        out["gpu_provider"] = slot.gpu_provider
    if slot.gpu_spot_price_usd_per_hour is not None:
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
    # Models occasionally wrap output in ```json ... ``` fences.
    if text.startswith("```"):
        text = text.strip("`")
        # After stripping backticks, an optional language tag may remain.
        if text.lower().startswith("json"):
            text = text[4:]
        text = text.strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        # Try to locate the first {...} block.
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


async def _try_gemini(user_payload: str) -> dict | None:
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
            model_name, system_instruction=SYSTEM_PROMPT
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


async def _try_groq(user_payload: str) -> dict | None:
    api_key = os.getenv("GROQ_API_KEY")
    if not api_key:
        return None
    return await _openai_compatible(
        provider="groq",
        api_key=api_key,
        base_url="https://api.groq.com/openai/v1",
        model=os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile"),
        user_payload=user_payload,
    )


async def _try_cerebras(user_payload: str) -> dict | None:
    api_key = os.getenv("CEREBRAS_API_KEY")
    if not api_key:
        return None
    return await _openai_compatible(
        provider="cerebras",
        api_key=api_key,
        base_url="https://api.cerebras.ai/v1",
        model=os.getenv("CEREBRAS_MODEL", "llama3.1-70b"),
        user_payload=user_payload,
    )


async def _try_mistral(user_payload: str) -> dict | None:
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
                {"role": "system", "content": SYSTEM_PROMPT},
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
            # Some SDKs return a list of content parts.
            text = "".join(
                getattr(p, "text", "") if not isinstance(p, str) else p
                for p in text
            )
        return _parse_json_text(text or "")
    except Exception as exc:
        log.warning("mistral provider failed: %s", exc)
        return None


async def _try_openrouter(user_payload: str) -> dict | None:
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
    )


async def _try_cloudflare(user_payload: str) -> dict | None:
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
                {"role": "system", "content": SYSTEM_PROMPT},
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


async def _try_cohere(user_payload: str) -> dict | None:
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
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_payload},
            ],
            response_format={"type": "json_object"},
        )
        # Cohere v2 chat response: resp.message.content -> list of content blocks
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


async def _try_openai(user_payload: str) -> dict | None:
    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        return None
    return await _openai_compatible(
        provider="openai",
        api_key=api_key,
        base_url=None,
        model=os.getenv("OPENAI_MODEL", "gpt-4o-mini"),
        user_payload=user_payload,
    )


async def _openai_compatible(
    *,
    provider: str,
    api_key: str,
    base_url: str | None,
    model: str,
    user_payload: str,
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
                {"role": "system", "content": SYSTEM_PROMPT},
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
    """
    user_payload = _build_user_payload(job, best, trace)

    for name, fn in _PROVIDERS:
        try:
            data = await fn(user_payload)
        except Exception as exc:
            # Each _try_* already swallows its own exceptions; this is a
            # belt-and-braces guard so a buggy provider can't break explain().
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
