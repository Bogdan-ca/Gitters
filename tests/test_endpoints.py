"""Tests for the FastAPI surface in api/main.py.

No DB, no network. ``init_db`` and ``load.configure`` are patched out so
the lifespan handler stays inert; every endpoint dependency is mocked
inline per test.
"""
from __future__ import annotations

import sys
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from api.contracts import (
    BudgetStatus,
    CarbonComponents,
    Decision,
    LiveRegionState,
    LiveSnapshot,
)


# --- helpers ----------------------------------------------------------------


def _make_decision(**overrides) -> Decision:
    defaults = dict(
        job_id="job-1",
        region="DE",
        start_time=datetime(2026, 5, 9, 12, 0, tzinfo=timezone.utc),
        components=CarbonComponents(
            execution_carbon_g=100.0,
            transfer_carbon_g=10.0,
            coldstart_carbon_g=5.0,
            total_carbon_g=115.0,
        ),
        naive_estimate_g=200.0,
        honest_savings_g=85.0,
        curtailment_active=False,
        budget_remaining_g=4000.0,
        explanation="picked DE for low intensity",
        rejected_alternatives=[],
    )
    defaults.update(overrides)
    return Decision(**defaults)


def _make_budget_status(**overrides) -> BudgetStatus:
    defaults = dict(
        team="acme",
        allocated_g=10000.0,
        consumed_g=2500.0,
        remaining_g=7500.0,
        projected_overrun_pct=0.0,
    )
    defaults.update(overrides)
    return BudgetStatus(**defaults)


def _make_live_state(region: str = "DE") -> LiveRegionState:
    return LiveRegionState(
        region=region,
        display_name="Germany",
        lat=52.52,
        lng=13.40,
        as_of=datetime(2026, 5, 9, 12, 0, tzinfo=timezone.utc),
        intensity_g_per_kwh=300.0,
        intensity_source="electricitymaps",
        fossil_pct=40.0,
    )


def _make_live_snapshot() -> LiveSnapshot:
    return LiveSnapshot(
        fetched_at=datetime(2026, 5, 9, 12, 5, tzinfo=timezone.utc),
        regions=[_make_live_state("DE"), _make_live_state("FR")],
    )


def _valid_manifest() -> dict:
    deadline = datetime.now(timezone.utc) + timedelta(hours=12)
    return {
        "job_id": "job-1",
        "deadline": deadline.isoformat(),
        "compute": {"cpu": 4, "memory_gb": 8},
        "estimated_kwh": 10.0,
        "data_size_gb": 5.0,
        "source_region": "DE",
        "allowed_regions": ["DE", "FR"],
        "priority": "medium",
        "team": "acme",
        "mode": "honest",
    }


@asynccontextmanager
async def _noop_lifespan(_app):
    """Replace the real lifespan so init_db / load.configure aren't invoked."""
    yield


@pytest.fixture
def client():
    """TestClient with the lifespan stubbed and the DB layer patched out."""
    with patch("api.main.init_db", new=AsyncMock(return_value=None)), \
         patch("api.load.configure", new=AsyncMock(return_value=None)):
        # The lifespan also opens a connection and queries regions; replacing
        # the lifespan_context entirely is the cleanest way to keep the test
        # off SQLite without monkey-patching aiosqlite.
        from api.main import app
        original = app.router.lifespan_context
        app.router.lifespan_context = _noop_lifespan
        try:
            with TestClient(app) as c:
                yield c
        finally:
            app.router.lifespan_context = original


# --- /healthz ---------------------------------------------------------------


def test_healthz(client):
    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


# --- POST /jobs -------------------------------------------------------------


def test_post_jobs_returns_decision(client):
    decision = _make_decision()
    with patch("api.orchestrator.run", new=AsyncMock(return_value=decision)):
        resp = client.post("/jobs", json=_valid_manifest())

    assert resp.status_code == 200
    body = resp.json()
    assert body["job_id"] == "job-1"
    assert body["region"] == "DE"
    assert body["components"]["total_carbon_g"] == 115.0
    assert body["explanation"].startswith("picked DE")


def test_post_jobs_returns_503_on_runtime_error(client):
    with patch("api.orchestrator.run",
               new=AsyncMock(side_effect=RuntimeError("no slot"))):
        resp = client.post("/jobs", json=_valid_manifest())

    assert resp.status_code == 503
    assert "no slot" in resp.json()["detail"]


def test_post_jobs_validates_manifest(client):
    bad = _valid_manifest()
    bad.pop("job_id")
    resp = client.post("/jobs", json=bad)
    assert resp.status_code == 422


# --- GET /budgets/{team} ----------------------------------------------------


def test_get_budget_returns_status(client):
    status = _make_budget_status()
    with patch("api.budget.status", new=AsyncMock(return_value=status)):
        resp = client.get("/budgets/acme")

    assert resp.status_code == 200
    body = resp.json()
    assert body["team"] == "acme"
    assert body["allocated_g"] == 10000.0
    assert body["remaining_g"] == 7500.0


def test_get_budget_returns_404_for_unknown_team(client):
    with patch("api.budget.status", new=AsyncMock(return_value=None)):
        resp = client.get("/budgets/ghost")

    assert resp.status_code == 404
    assert "ghost" in resp.json()["detail"]


# --- GET /decisions ---------------------------------------------------------


def test_get_decisions_passes_query_params(client):
    list_recent = AsyncMock(return_value=[])
    with patch("api.decisions.list_recent", new=list_recent):
        resp = client.get("/decisions", params={"team": "acme", "limit": 10})

    assert resp.status_code == 200
    assert resp.json() == []
    list_recent.assert_awaited_once()
    kwargs = list_recent.await_args.kwargs
    assert kwargs["team"] == "acme"
    assert kwargs["limit"] == 10
    # ``since`` is parsed by FastAPI; absent means None.
    assert kwargs["since"] is None or isinstance(kwargs["since"], datetime)


def test_get_decisions_invalid_limit(client):
    resp_low = client.get("/decisions", params={"limit": 0})
    resp_high = client.get("/decisions", params={"limit": 2000})
    assert resp_low.status_code == 422
    assert resp_high.status_code == 422


# --- GET /load --------------------------------------------------------------


def test_get_load_returns_fleet_summary(client):
    fake_snaps = [
        MagicMock(
            active=3,
            capacity=10,
            as_dict=MagicMock(return_value={
                "region": "DE", "active": 3, "capacity": 10,
                "utilization": 0.3,
            }),
        ),
        MagicMock(
            active=5,
            capacity=10,
            as_dict=MagicMock(return_value={
                "region": "FR", "active": 5, "capacity": 10,
                "utilization": 0.5,
            }),
        ),
    ]
    with patch("api.load.snapshot", new=AsyncMock(return_value=fake_snaps)):
        resp = client.get("/load")

    assert resp.status_code == 200
    body = resp.json()
    assert "regions" in body
    assert len(body["regions"]) == 2
    assert body["total_active"] == 8
    assert body["total_capacity"] == 20
    assert body["fleet_utilization"] == pytest.approx(0.4)


# --- GET /live --------------------------------------------------------------


def test_get_live_returns_snapshot(client):
    snap = _make_live_snapshot()
    with patch("api.live.snapshot", new=AsyncMock(return_value=snap)):
        resp = client.get("/live")

    assert resp.status_code == 200
    body = resp.json()
    assert {r["region"] for r in body["regions"]} == {"DE", "FR"}
    assert body["regions"][0]["display_name"] == "Germany"


def test_get_live_region_returns_state(client):
    state = _make_live_state("DE")
    with patch("api.live.snapshot_one", new=AsyncMock(return_value=state)):
        resp = client.get("/live/DE")

    assert resp.status_code == 200
    body = resp.json()
    assert body["region"] == "DE"
    assert body["lat"] == 52.52
    assert body["lng"] == 13.40


def test_get_live_region_unknown_returns_404(client):
    with patch("api.live.snapshot_one", new=AsyncMock(return_value=None)):
        resp = client.get("/live/XX")

    assert resp.status_code == 404
    assert "XX" in resp.json()["detail"]
