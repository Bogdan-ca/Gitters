"""Unit tests for the multi-provider LLM fallback chain in ``api/agent.py``.

Strategy: never touch the real provider SDKs. Every ``_try_<provider>``
function in ``api.agent`` is patched directly so we can deterministically
control which provider "wins" in the chain. No network, no API keys.
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from api import agent
from api.agent import _template_explanation, explain
from api.contracts import (
    CandidateResult,
    CandidateSlot,
    Compute,
    JobManifest,
    RejectedAlternative,
)


# --- env / chain housekeeping -----------------------------------------------

_PROVIDER_ENV_VARS = (
    "GEMINI_API_KEY",
    "GROQ_API_KEY",
    "CEREBRAS_API_KEY",
    "MISTRAL_API_KEY",
    "OPENROUTER_API_KEY",
    "CLOUDFLARE_AI_TOKEN",
    "CLOUDFLARE_ACCOUNT_ID",
    "COHERE_API_KEY",
    "OPENAI_API_KEY",
)

_TRY_FUNCS = (
    "_try_gemini",
    "_try_groq",
    "_try_cerebras",
    "_try_mistral",
    "_try_openrouter",
    "_try_cloudflare",
    "_try_cohere",
    "_try_openai",
)


@pytest.fixture(autouse=True)
def _scrub_provider_env(monkeypatch):
    """Remove every provider key so unmocked ``_try_*`` calls are no-ops.

    ``raising=False`` because most of these never appear in a CI shell.
    """
    for var in _PROVIDER_ENV_VARS:
        monkeypatch.delenv(var, raising=False)


def _patch_all_providers_to_none(monkeypatch) -> dict[str, AsyncMock]:
    """Replace every ``_try_*`` with an AsyncMock returning ``None``.

    The ``_PROVIDERS`` list is built at import time from direct function
    references, so patching the module attribute alone has no effect — we
    must rebuild ``_PROVIDERS`` to point at the mocks. Returns a dict so
    individual tests can override or assert call counts.
    """
    mocks: dict[str, AsyncMock] = {}
    for name in _TRY_FUNCS:
        m = AsyncMock(return_value=None)
        monkeypatch.setattr(agent, name, m)
        mocks[name] = m

    # Rebuild the chain so it points at our mocks. The provider order in
    # _PROVIDERS mirrors _TRY_FUNCS one-to-one.
    new_chain = [
        (name.removeprefix("_try_"), mocks[name]) for name in _TRY_FUNCS
    ]
    monkeypatch.setattr(agent, "_PROVIDERS", new_chain)
    return mocks


# --- helpers (mirrors tests/test_optimizer.py) ------------------------------


def make_job(**overrides) -> JobManifest:
    defaults = dict(
        job_id="test-job",
        deadline=datetime.now(timezone.utc) + timedelta(hours=12),
        compute=Compute(cpu=4, memory_gb=8),
        estimated_kwh=10.0,
        data_size_gb=5.0,
        source_region="DE",
        allowed_regions=["DE", "FR", "ES"],
        priority="medium",
        team="acme-research",
        mode="honest",
    )
    defaults.update(overrides)
    return JobManifest(**defaults)


def _result(region: str, total_g: float, base: datetime) -> CandidateResult:
    slot = CandidateSlot(
        region=region,
        start_time=base,
        intensity_g_per_kwh=total_g / 10.0 if total_g else 50.0,
        fossil_pct=20.0,
    )
    return CandidateResult(
        slot=slot,
        execution_g=total_g,
        transfer_g=0.0,
        coldstart_g=0.0,
        total_g=total_g,
        naive_g=total_g + 100.0,
        curtailment_active=False,
        negative_price_active=False,
    )


def make_trace() -> list[CandidateResult]:
    base = datetime(2026, 5, 9, 12, 0, tzinfo=timezone.utc)
    return [
        _result("FR", 80.0, base),
        _result("DE", 400.0, base),
        _result("ES", 200.0, base),
    ]


# --- tests ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_template_fallback_when_no_keys_set(monkeypatch):
    # Autouse fixture already removed every key. No provider is patched, so
    # every _try_* will short-circuit on the missing-key check and we'll
    # land on the templated fallback.
    trace = make_trace()
    best = trace[0]  # FR, lowest total_g
    job = make_job()

    explanation, rejected = await explain(job, best, trace)

    assert isinstance(explanation, str)
    assert "FR" in explanation
    assert "gCO2" in explanation
    # Template format: "{region} selected with {N} gCO2 total (execution …)."
    assert explanation.startswith("FR selected with ")
    assert " gCO2 total" in explanation
    assert "execution" in explanation
    # Up to 3 alternatives — there are 2 in this trace besides ``best``.
    assert len(rejected) == 2
    assert all(isinstance(r, RejectedAlternative) for r in rejected)


@pytest.mark.asyncio
async def test_first_provider_in_chain_wins(monkeypatch):
    mocks = _patch_all_providers_to_none(monkeypatch)
    mocks["_try_gemini"].return_value = {
        "explanation": "from gemini",
        "rejected_alternatives": [],
    }

    trace = make_trace()
    best = trace[0]
    job = make_job()

    explanation, rejected = await explain(job, best, trace)

    assert explanation == "from gemini"
    assert rejected == []
    # Gemini wins → no later provider should have been called.
    assert mocks["_try_gemini"].call_count == 1
    for later in (
        "_try_groq",
        "_try_cerebras",
        "_try_mistral",
        "_try_openrouter",
        "_try_cloudflare",
        "_try_cohere",
        "_try_openai",
    ):
        assert mocks[later].call_count == 0, f"{later} should not have been called"


@pytest.mark.asyncio
async def test_falls_through_to_next_provider_on_none(monkeypatch):
    mocks = _patch_all_providers_to_none(monkeypatch)
    mocks["_try_gemini"].return_value = None
    mocks["_try_groq"].return_value = {
        "explanation": "from groq",
        "rejected_alternatives": [],
    }

    trace = make_trace()
    best = trace[0]
    job = make_job()

    explanation, _ = await explain(job, best, trace)

    assert explanation == "from groq"
    assert mocks["_try_gemini"].call_count == 1
    assert mocks["_try_groq"].call_count == 1
    assert mocks["_try_cerebras"].call_count == 0


@pytest.mark.asyncio
async def test_falls_through_on_malformed_json(monkeypatch):
    """Missing ``rejected_alternatives`` is fine (defaults to []).

    The validator only rejects on truly malformed payloads — non-dict, no
    explanation, non-list rejected. Use a non-list rejected to force a miss.
    """
    mocks = _patch_all_providers_to_none(monkeypatch)
    # Non-list rejected_alternatives → validator returns None.
    mocks["_try_gemini"].return_value = {
        "explanation": "ok",
        "rejected_alternatives": "not-a-list",
    }
    mocks["_try_groq"].return_value = {
        "explanation": "from groq",
        "rejected_alternatives": [],
    }

    trace = make_trace()
    best = trace[0]
    job = make_job()

    explanation, _ = await explain(job, best, trace)

    assert explanation == "from groq"
    assert mocks["_try_gemini"].call_count == 1
    assert mocks["_try_groq"].call_count == 1


@pytest.mark.asyncio
async def test_rejected_alternatives_capped_at_three(monkeypatch):
    mocks = _patch_all_providers_to_none(monkeypatch)
    mocks["_try_gemini"].return_value = {
        "explanation": "ok",
        "rejected_alternatives": [
            {"option": f"R{i} @ 12:00", "carbon_g": 100 + i, "reason": f"reason {i}"}
            for i in range(5)
        ],
    }

    trace = make_trace()
    best = trace[0]
    job = make_job()

    _, rejected = await explain(job, best, trace)

    assert len(rejected) == 3
    # Order preserved: first three from the input list.
    assert rejected[0].option == "R0 @ 12:00"
    assert rejected[2].option == "R2 @ 12:00"


@pytest.mark.asyncio
async def test_rejected_alternatives_loose_coerce(monkeypatch):
    mocks = _patch_all_providers_to_none(monkeypatch)
    mocks["_try_gemini"].return_value = {
        "explanation": "ok",
        "rejected_alternatives": [
            {"option": "FR @ 12:00", "carbon_g": "1234", "reason": "more"},
        ],
    }

    trace = make_trace()
    best = trace[0]
    job = make_job()

    _, rejected = await explain(job, best, trace)

    assert len(rejected) == 1
    assert rejected[0].carbon_g == 1234.0
    assert isinstance(rejected[0].carbon_g, float)
    assert rejected[0].option == "FR @ 12:00"
    assert rejected[0].reason == "more"


def test_template_fallback_returns_correct_signature():
    trace = make_trace()
    best = trace[0]

    result = _template_explanation(best, trace)

    assert isinstance(result, tuple)
    assert len(result) == 2
    text, rejected = result
    assert isinstance(text, str)
    assert " selected with " in text
    assert " gCO2 total" in text
    assert isinstance(rejected, list)
    assert len(rejected) <= 3
    assert all(isinstance(r, RejectedAlternative) for r in rejected)


@pytest.mark.asyncio
async def test_explain_with_only_one_candidate(monkeypatch):
    # No providers patched → falls through to template (autouse scrubs env).
    base = datetime(2026, 5, 9, 12, 0, tzinfo=timezone.utc)
    only = _result("DE", 400.0, base)
    job = make_job(allowed_regions=["DE"], source_region="DE")

    explanation, rejected = await explain(job, only, [only])

    assert isinstance(explanation, str)
    assert "DE" in explanation
    # No "other" candidates → empty list, no IndexError.
    assert rejected == []


@pytest.mark.asyncio
async def test_template_fallback_used_when_all_providers_return_none(monkeypatch):
    mocks = _patch_all_providers_to_none(monkeypatch)

    trace = make_trace()
    best = trace[0]
    job = make_job()

    explanation, rejected = await explain(job, best, trace)

    # Every provider was consulted in order.
    for name in _TRY_FUNCS:
        assert mocks[name].call_count == 1, f"{name} should have been called once"
    # And we landed on the deterministic template.
    assert explanation.startswith("FR selected with ")
    assert "FR" in explanation
    assert len(rejected) == 2
