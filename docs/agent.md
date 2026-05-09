# Explanation Agent

The agent at `api/agent.py` is the narration layer that turns the
optimizer's structured trace into a 2–3 sentence English explanation and a
short list of rejected alternatives. It has **no scheduling authority**: it
narrates a decision the optimizer has already made.

For the request/response surface around the agent see [`api.md`](api.md).
For the trace it consumes see [`optimizer.md`](optimizer.md). For
`CandidateResult` / `RejectedAlternative` field definitions see
[`contracts.md`](contracts.md).

## Public API

```python
async def explain(
    job: JobManifest,
    best: CandidateResult,
    trace: list[CandidateResult],
) -> tuple[str, list[RejectedAlternative]]:
```

Inputs:

- `job` — the original `JobManifest`. Used only to surface job metadata
  (id, deadline, mode) into the user payload.
- `best` — the slot the optimizer chose.
- `trace` — the full per-slot trace returned by `optimize()`.

Output: `(explanation, rejected_alternatives)`.

- `explanation` is a non-empty string. Never `None`. Never raises.
- `rejected_alternatives` is a list of `RejectedAlternative`, length
  capped at 3 even if the LLM emitted more.

This signature is **locked**: the orchestrator calls `explain` exactly
this way and the `Decision` model expects exactly these fields. New
providers, new fallbacks, and new prompt content can be added without
breaking callers.

## System prompt

The exact string passed to every provider as the system message:

```text
You are GreenShift's explanation agent. You receive a
trace of carbon-cost calculations for candidate (region, time) slots and
the chosen slot. Your job: produce a 2–3 sentence explanation and up to
3 rejected alternatives.

Hard rules:
- You never decide which slot was chosen. The trace is ground truth.
- Use ONLY numbers, regions, and timestamps from the trace.
- Do not invent regions, intensities, or savings.
- Output JSON: {"explanation": str, "rejected_alternatives": [...]}.
```

Why each rule exists:

- **"You never decide which slot was chosen. The trace is ground truth."**
  The optimizer is the only authority on selection. The LLM's role is
  reduced to narration, so a hallucinated region cannot end up in the
  `Decision` (and the validator rejects responses that don't fit the
  expected shape).
- **"Use ONLY numbers, regions, and timestamps from the trace."** Without
  this, models will helpfully invent statistics ("FR is typically the
  cleanest grid in Europe", "this saves about 200 kg of CO2 vs DE") that
  are not backed by the trace. We need every number in the explanation
  to be cited from the trace fields the optimizer actually computed.
- **"Do not invent regions, intensities, or savings."** Belt-and-braces.
  Even with the previous rule, repeated trials show models occasionally
  cite plausible-sounding regions that aren't in `allowed_regions`. This
  rule reinforces the hallucination guard.
- **"Output JSON: {...}"** The validator expects strict JSON. Most
  providers natively support `response_format={"type": "json_object"}`;
  the prompt rule covers the few that don't.

## User payload construction

```python
def _build_user_payload(job, best, trace):
    others = [r for r in trace if r is not best]
    others.sort(key=lambda r: r.total_g)
    truncated = [best] + others[: _MAX_TRACE_FOR_LLM - 1]
    payload = {
        "job": {...},
        "best": _slot_payload(best),
        "candidates": [_slot_payload(r) for r in truncated],
    }
    return json.dumps(payload, default=str)
```

`_MAX_TRACE_FOR_LLM = 12`. The LLM only sees the chosen slot plus the 11
nearest by total carbon. This caps the prompt size — at 240 candidate
slots a full trace would be wasteful (most of the long tail is high-carbon
and uninteresting), and many free-tier model context windows would be
strained on the larger prompt.

Per-slot payload (`_slot_payload`):

```json
{
  "region": "FR",
  "start_time": "2026-05-10T03:00:00+00:00",
  "intensity_g_per_kwh": 80.0,
  "fossil_pct": 10.0,
  "total_g": 824.8,
  "naive_g": 800.0,
  "is_negative_price": false,
  "day_ahead_price_eur_per_mwh": 24.5,
  "weather_narrative": "Light winds, partly cloudy.",
  "gb_intensity_index": "low",
  "gpu_provider": "vast.ai",
  "gpu_spot_price_usd_per_hour": 0.42
}
```

Optional fields (`weather_narrative`, `gb_intensity_index`, `gpu_provider`,
`gpu_spot_price_usd_per_hour`) are only included when they're populated,
so the prompt stays small for slots without weather or GPU context.

## Provider chain

```python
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
```

`explain` walks the chain in order. The first provider that returns a
well-formed JSON response wins. Each `_try_*` returns `dict | None` and
swallows its own exceptions, so a single broken provider cannot break the
chain. If every provider misses, the deterministic templated fallback
runs. The order is: free / hosted demo tiers first, paid commercial APIs
last, then template.

### 1. Gemini

```python
async def _try_gemini(user_payload: str) -> dict | None:
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        return None
    import google.generativeai as genai  # lazy
    model = genai.GenerativeModel(
        os.getenv("GEMINI_MODEL", "gemini-2.5-flash-lite"),
        system_instruction=SYSTEM_PROMPT,
    )
    response = await model.generate_content_async(
        user_payload,
        generation_config={"response_mime_type": "application/json"},
    )
    return _parse_json_text(getattr(response, "text", "") or "")
```

| Property      | Value                                            |
| ------------- | ------------------------------------------------ |
| Env var       | `GEMINI_API_KEY`, `GEMINI_MODEL` (optional)      |
| Default model | `gemini-2.5-flash-lite`                          |
| Endpoint      | Native Google Generative AI SDK                  |
| SDK import    | Lazy: `import google.generativeai`               |

### 2. Groq

OpenAI-compatible chat completions endpoint at
`https://api.groq.com/openai/v1`.

| Property      | Value                                |
| ------------- | ------------------------------------ |
| Env var       | `GROQ_API_KEY`, `GROQ_MODEL`         |
| Default model | `llama-3.3-70b-versatile`            |
| Endpoint      | OpenAI-compatible                    |
| SDK import    | Lazy: `from openai import AsyncOpenAI` |

Implementation routes through `_openai_compatible(...)`.

### 3. Cerebras

OpenAI-compatible at `https://api.cerebras.ai/v1`.

| Property      | Value                                 |
| ------------- | ------------------------------------- |
| Env var       | `CEREBRAS_API_KEY`, `CEREBRAS_MODEL`  |
| Default model | `llama3.1-70b`                        |
| Endpoint      | OpenAI-compatible                     |
| SDK import    | Lazy: `from openai import AsyncOpenAI`|

### 4. Mistral

Native Mistral SDK with the v2 chat API.

| Property      | Value                                  |
| ------------- | -------------------------------------- |
| Env var       | `MISTRAL_API_KEY`, `MISTRAL_MODEL`     |
| Default model | `mistral-large-latest`                 |
| Endpoint      | Native `mistralai.Mistral` SDK         |
| SDK import    | Lazy: `from mistralai import Mistral`  |

The handler also normalizes the chat response: some `mistralai` versions
return `content` as `list[ContentChunk]` rather than a string, so the
handler joins the parts.

### 5. OpenRouter

OpenAI-compatible at `https://openrouter.ai/api/v1`. Defaults to a free-tier
Llama model so the demo path runs with a zero-cost API key.

| Property      | Value                                                    |
| ------------- | -------------------------------------------------------- |
| Env var       | `OPENROUTER_API_KEY`, `OPENROUTER_MODEL`                 |
| Default model | `meta-llama/llama-3.3-70b-instruct:free`                 |
| Endpoint      | OpenAI-compatible                                        |
| SDK import    | Lazy: `from openai import AsyncOpenAI`                   |

### 6. Cloudflare AI

Raw `httpx.AsyncClient` POST against the Cloudflare Workers AI REST
endpoint. Cloudflare's API isn't OpenAI-compatible enough to share the
helper.

```python
url = (
    f"https://api.cloudflare.com/client/v4/accounts/{account}"
    f"/ai/run/{model}"
)
body = {"messages": [{"role": "system", ...}, {"role": "user", ...}]}
async with httpx.AsyncClient(timeout=30.0) as client:
    r = await client.post(url, headers={"Authorization": f"Bearer {token}"}, json=body)
    r.raise_for_status()
    data = r.json()
text = (data.get("result") or {}).get("response") or ""
```

| Property      | Value                                                       |
| ------------- | ----------------------------------------------------------- |
| Env vars      | `CLOUDFLARE_AI_TOKEN`, `CLOUDFLARE_ACCOUNT_ID`, `CLOUDFLARE_AI_MODEL` |
| Default model | `@cf/meta/llama-3.3-70b-instruct-fp8-fast`                  |
| Endpoint      | Raw `POST` via `httpx.AsyncClient`                          |
| SDK import    | Lazy: `import httpx`                                        |

### 7. Cohere

Native Cohere v2 async SDK with `response_format={"type": "json_object"}`.

| Property      | Value                                |
| ------------- | ------------------------------------ |
| Env var       | `COHERE_API_KEY`, `COHERE_MODEL`     |
| Default model | `command-r-plus`                     |
| Endpoint      | Native `cohere.AsyncClientV2`        |
| SDK import    | Lazy: `import cohere`                |

The Cohere v2 chat response is `resp.message.content` — a list of content
parts. The handler walks the list and joins their `.text` attributes.

### 8. OpenAI

OpenAI-compatible call through the official SDK with `base_url=None`
(defaults to `api.openai.com`).

| Property      | Value                                  |
| ------------- | -------------------------------------- |
| Env var       | `OPENAI_API_KEY`, `OPENAI_MODEL`       |
| Default model | `gpt-4o-mini`                          |
| Endpoint      | OpenAI-compatible (canonical)          |
| SDK import    | Lazy: `from openai import AsyncOpenAI` |

### 9. Templated fallback

```python
def _template_explanation(best, trace):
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
```

Always succeeds. Reads only fields from the trace. Never makes a network
call. The contract this enforces:

> **The API never returns a 500 from the LLM.** If every provider is
> missing credentials or returning malformed JSON, `explain()` still
> returns a short factual sentence so the `Decision` is well-formed.

## Validation loop

Each `_try_*` returns `dict | None`. `explain()` validates with
`_validate_response`:

```python
def _validate_response(data):
    if not isinstance(data, dict):
        return None
    explanation = data.get("explanation")
    if not isinstance(explanation, str) or not explanation.strip():
        return None
    raw_rejected = data.get("rejected_alternatives", [])
    if not isinstance(raw_rejected, list):
        return None
    rejected = []
    for item in raw_rejected[: _MAX_REJECTED]:
        if not isinstance(item, dict):
            continue
        try:
            option   = str(item.get("option", "")).strip()
            reason   = str(item.get("reason", "")).strip()
            carbon_g = float(item.get("carbon_g", 0))
        except (TypeError, ValueError):
            continue
        if not option or not reason:
            continue
        rejected.append(RejectedAlternative(option=option, carbon_g=carbon_g, reason=reason))
    return explanation.strip(), rejected
```

If validation returns `None`, the chain falls through to the next
provider. So three failure modes — credential missing, network error,
malformed JSON — all degrade gracefully into "try the next provider".

`_MAX_REJECTED = 3`: even if a provider returns 7 rejected alternatives,
only the first three are kept. This keeps the dashboard readable and
prevents hostile prompts from bloating the response.

`_parse_json_text` is tolerant of common model misbehaviors: it strips
` ```json … ``` ` fences and falls back to extracting the first
`{ … }` block via `find('{')` / `rfind('}')` if the response isn't
strict JSON.

## Trace truncation rule

Already mentioned above but worth its own note: the LLM only ever sees
the **best slot plus the 11 next-best by `total_g`**, capped at 12 slots.
The cap is the constant `_MAX_TRACE_FOR_LLM = 12` near the top of
`api/agent.py`. With 240 candidate slots in a typical orchestrator run,
this is roughly a 95% size reduction on the prompt, and the omitted slots
are exactly the long tail of high-carbon options the model would never
have promoted to a `RejectedAlternative` anyway.

## Snapshot-at-import-time of `_PROVIDERS`

`_PROVIDERS` is a module-level list, snapshotted at import time. Tests
that monkey-patch `_try_gemini` and friends to simulate failures must
also rebuild the list, e.g.:

```python
import api.agent as agent

async def fake(_): return None

agent._try_gemini = fake
agent._try_groq   = fake
# ...
agent._PROVIDERS = [
    ("gemini", agent._try_gemini),
    ("groq",   agent._try_groq),
    # ...
]
```

This footgun surfaced during testing — patching `agent._try_gemini`
without rebuilding `_PROVIDERS` left the *original* function reference in
the tuple, so the monkey-patch had no effect and the test happily called
the real provider. `tests/test_agent_fallback.py` rebuilds the list after
patching.

## Adding a new provider

1. Write an async `_try_X(user_payload: str) -> dict | None` function.
   Follow the existing pattern: read env vars, lazy-import the SDK,
   swallow exceptions and return `None`, log warnings.
2. Append `("X", _try_X)` to `_PROVIDERS` at the position you want in
   the chain (free tiers first by convention).
3. Document the env vars in `.env.example`.
4. If the provider isn't OpenAI-compatible, write the request directly
   with `httpx.AsyncClient` (`_try_cloudflare` is the reference).
5. Add a test in `tests/test_agent_fallback.py` that exercises both
   success and failure paths. Remember to rebuild `_PROVIDERS` if you're
   monkey-patching.

The signature contract is the only requirement: anything that returns
`dict | None` (where `dict` parses through `_validate_response`) plugs
into the chain unchanged.

## Worked behavior

Inputs (truncated):

```json
{
  "job": {"job_id": "train-xyz", "mode": "honest", ...},
  "best": {"region": "FR", "total_g": 824.8, "naive_g": 800.0, ...},
  "candidates": [
    {"region": "FR", "total_g": 824.8, ...},
    {"region": "ES", "total_g": 2062.0, ...},
    {"region": "DE", "total_g": 4900.0, ...}
  ]
}
```

Expected response (well-formed, kept):

```json
{
  "explanation": "Selected FR at 2026-05-10T03:00:00Z (825 gCO2): low fossil share keeps execution near grid average. ES and DE were rejected at 2.06 and 4.9 kg respectively — DE hit the marginal-gas threshold.",
  "rejected_alternatives": [
    {
      "option": "ES @ 2026-05-10T03:00:00Z",
      "carbon_g": 2062.0,
      "reason": "+1237 gCO2 vs best — higher grid average and cross-region overhead"
    },
    {
      "option": "DE @ 2026-05-10T03:00:00Z",
      "carbon_g": 4900.0,
      "reason": "+4075 gCO2 vs best — fossil_pct over threshold, marginal estimator triggers"
    }
  ]
}
```

If the response is malformed (missing `explanation`, `rejected_alternatives`
not a list, items missing `option` or `reason`), `_validate_response`
returns `None` and the chain falls through to the next provider. If every
provider misses, `_template_explanation` returns:

```text
Selected FR at 2026-05-10T03:00:00+00:00 with total 825 gCO2.
```

Plus three rejected alternatives generated mechanically from the trace.

## See also

- [`optimizer.md`](optimizer.md) — produces the trace the agent narrates.
- [`api.md`](api.md) — `Decision.explanation` is what this returns.
- [`contracts.md`](contracts.md) — `RejectedAlternative` shape.
- [`architecture.md`](architecture.md) — agent's place in the overall flow.
