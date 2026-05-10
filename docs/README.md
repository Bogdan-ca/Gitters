# GreenShift documentation

**🟢 Live demo:** [huggingface.co/spaces/Bogdan-ca/greenshift](https://huggingface.co/spaces/Bogdan-ca/greenshift) — deployed on Hugging Face Spaces. Direct app URL: [bogdan-ca-greenshift.hf.space](https://bogdan-ca-greenshift.hf.space).

Carbon-aware workload scheduler. The deterministic optimizer makes every
decision; an LLM only narrates what was already decided.

## Where to start

| If you want to… | Read |
|---|---|
| Get the system running locally | [setup.md](./setup.md) |
| Understand the architecture | [architecture.md](./architecture.md) |
| See every data source we tap | [adapters.md](./adapters.md) |
| Hit an HTTP endpoint | [api.md](./api.md) |
| Grok the data shapes | [contracts.md](./contracts.md) |
| Understand how slots get scored | [optimizer.md](./optimizer.md) |
| Configure the LLM narration | [agent.md](./agent.md) |
| Operate the demo / prewarm cache | [operations.md](./operations.md) |
| Add a new adapter or region | [development.md](./development.md) |
| Find a test for X | [testing.md](./testing.md) |
| Read about budgets, decisions, the load tracker | [internals.md](./internals.md) |
| Get a sustainability snapshot per region | [api.md](./api.md#get-sustainability) (endpoint), [sustainability-sources.md](./sustainability-sources.md) (full source catalog) |
| See the original design plan | [architecture-plan.md](./architecture-plan.md) |

## One-paragraph mental model

A `JobManifest` lands at `POST /jobs`. The orchestrator builds a
`(region × hour)` candidate grid up to the deadline. Every adapter
implements the same two-method protocol — `name` + `async hydrate(slots)` —
and mutates only the fields it owns on each `CandidateSlot`. The
optimizer scores every slot under the chosen `mode`, picks the lowest
total carbon, and returns a `Decision`. The LLM agent narrates the trace
through a multi-provider fallback chain. Every adapter silent-skips on
missing keys or failed HTTP, so the pipeline always returns *some*
decision — never raises a 500 from a flaky upstream.

## Coverage at a glance

- **20 regions** — EU (DE, DK1, ES, RO, FR, GB, NL, BE, AT, PT, IT-NORD, PL, SE3, FI, NO2) + US (CAL, TEX, NY, MIDA, NW).
- **43 adapters in pipeline** — carbon, prices, generation mix, weather (5 sources), GPU pricing (3 sources), cloud pricing (5 sources), water / drought / streamflow, air quality, community burden, e-waste, embodied carbon, country fallbacks, annual emission factors, regulatory + operator badges, and a mock baseline that lets every live source overwrite a synthetic floor.
- **8-step LLM provider chain** — Gemini → Groq → Cerebras → Mistral → OpenRouter → Cloudflare → Cohere → OpenAI → templated fallback.
- **15 HTTP endpoints** — `/healthz`, `/jobs`, `/budgets/{team}`, `/decisions`, `/load`, `/live`, `/live/{region}`, `/sustainability`, `/sustainability/{region}`, `/simulation/state`, `/simulation/start`, `/simulation/stop`, `/simulation/pairs`, `/simulation/insights`, `/agent/plan`, plus `/openapi.json` and `/docs`.
- **115 unit tests, no external network** — adapter parsers, endpoints, optimizer, LLM fallback, fleet simulator, live snapshot cache, payload-shape regressions.

For a per-API user-facing how-to (signup links, smoke-test curls), see
the root-level [`HOW_TO_USE.md`](../HOW_TO_USE.md). The docs in this
folder are *internal* — they describe how each component is built and how
to extend it.
