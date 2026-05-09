# GreenShift

Carbon-aware workload scheduler. Deterministic optimizer makes decisions; an LLM explains them.

See `architecture-plan.md` (in the team's working doc) for the full design. This README is the minimum to get the three processes running.

## Setup

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # fill in tokens
python scripts/init_db.py
```

## Run

Three processes, three terminals.

```bash
# 1. backend
uvicorn api.main:app --reload --port 8000

# 2. dashboard
streamlit run dashboard/app.py --server.port 8501

# 3. benchmark (only when regenerating numbers)
python scripts/run_benchmark.py
```

## Repo layout

```
api/                FastAPI backend (single process)
  contracts.py      Frozen Pydantic models — DO NOT change after hour 1
  main.py           FastAPI app, 3 endpoints
  orchestrator.py   Job lifecycle
  optimizer.py      Pure deterministic optimizer
  agent.py          LLM explanation (no scheduling authority)
  budget.py         Per-team carbon quota enforcement
  decisions.py      Immutable decision log
  adapters/
    cache.py        SQLite TTL cache
    carbon.py       ElectricityMaps wrapper
    curtailment.py  ENTSO-E wrapper
  db/
    schema.sql      5 tables: cache, budgets, budget_ledger, decisions, regions
    connection.py   aiosqlite helper

dashboard/          Streamlit dashboard (single process)
scripts/            init_db, prewarm_cache, run_benchmark
benchmarks/         CSV outputs read by the dashboard waterfall tab
tests/              Pytest — optimizer is the testable core
```

## Module ownership

So nobody steps on each other:

| Module | Owner |
|---|---|
| `api/contracts.py` | shared, **frozen** after hour 1 |
| `api/optimizer.py` + tests | TBD |
| `api/agent.py` | TBD |
| `api/budget.py` + `api/decisions.py` | TBD |
| `api/adapters/*` | TBD |
| `dashboard/*` | TBD |
| `scripts/*` + benchmark | TBD |
