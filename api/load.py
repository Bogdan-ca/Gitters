"""In-memory per-region server-fleet simulator.

Models a pool of compute servers per region the way real load balancers see
them — each region has a finite concurrency, a baseline service-time
distribution, and a small chance of returning an error. The orchestrator
asks the fleet to ``accept`` a decision; the fleet either holds the slot
for a sampled service time and reports success, or rejects (saturated) /
errors (chaos injection).

Inspired by:
  - WireMock-style mock-fleet behaviour (response templating, fixed/jittered
    delays, fault injection) — https://www.wiremock.io
  - "High-performance mocking for load testing" — service-time distributions
    matter as much as throughput numbers.

State lives in this process — there is no persistence. The dashboard and
the load_balancer simulator read it through the ``/load`` HTTP endpoint.
"""
from __future__ import annotations

import asyncio
import os
import random
from dataclasses import dataclass, field
from typing import Iterable

# -- defaults (overridable per-region via env) -------------------------------

_DEFAULT_CAPACITY = 10            # concurrent in-flight slots per region
_DEFAULT_BASE_LATENCY_MS = 80.0   # baseline service time before jitter
_DEFAULT_JITTER_MS = 120.0        # uniform jitter on top of base
_DEFAULT_ERROR_RATE = 0.01        # 1% chaos error per accepted assignment

# Fallback runtime range when no per-region config tells us how long a job
# "occupies" a slot. Matters for the LB simulator dashboard cadence —
# longer than the API's own latency injection so saturation is visible.
_DEFAULT_RUNTIME_MIN_S = 4.0
_DEFAULT_RUNTIME_MAX_S = 12.0

# Hand-tuned per-region "personality" so the demo shows different fleet
# behaviour without configuration. Values picked to make the dashboard
# tell a story: FR has slow-but-clean nuclear, ES is fast but more
# error-prone (smaller fleet), DK1 is small and slow, RO is small.
_REGION_PERSONALITY: dict[str, dict[str, float]] = {
    "DE":  {"capacity": 14, "base_latency_ms":  60, "jitter_ms": 100, "error_rate": 0.005},
    "FR":  {"capacity": 12, "base_latency_ms": 110, "jitter_ms": 140, "error_rate": 0.003},
    "ES":  {"capacity":  8, "base_latency_ms":  70, "jitter_ms": 120, "error_rate": 0.020},
    "DK1": {"capacity":  6, "base_latency_ms": 130, "jitter_ms": 180, "error_rate": 0.010},
    "RO":  {"capacity":  6, "base_latency_ms": 100, "jitter_ms": 150, "error_rate": 0.015},
}


# -- types -------------------------------------------------------------------


@dataclass
class RegionConfig:
    capacity: int = _DEFAULT_CAPACITY
    base_latency_ms: float = _DEFAULT_BASE_LATENCY_MS
    jitter_ms: float = _DEFAULT_JITTER_MS
    error_rate: float = _DEFAULT_ERROR_RATE


@dataclass
class _RegionState:
    cfg: RegionConfig
    active: int = 0
    total_accepted: int = 0
    total_completed: int = 0
    total_failed: int = 0
    total_rejected: int = 0
    latency_samples_ms: list[float] = field(default_factory=list)


@dataclass
class AssignmentOutcome:
    """Returned by ``record_assignment``. Real LB's would surface these."""
    accepted: bool
    rejected: bool = False  # saturation: region was full
    failed: bool = False    # chaos: server returned an error
    latency_ms: float = 0.0
    region: str = ""


@dataclass
class LoadSnapshot:
    region: str
    active: int
    capacity: int
    utilization: float
    total_accepted: int
    total_completed: int
    total_failed: int
    total_rejected: int
    p50_latency_ms: float
    p95_latency_ms: float
    base_latency_ms: float
    error_rate: float

    def as_dict(self) -> dict:
        return {
            "region": self.region,
            "active": self.active,
            "capacity": self.capacity,
            "utilization": round(self.utilization, 3),
            "total_accepted": self.total_accepted,
            "total_completed": self.total_completed,
            "total_failed": self.total_failed,
            "total_rejected": self.total_rejected,
            "p50_latency_ms": round(self.p50_latency_ms, 1),
            "p95_latency_ms": round(self.p95_latency_ms, 1),
            "base_latency_ms": self.base_latency_ms,
            "error_rate": self.error_rate,
        }


# -- helpers -----------------------------------------------------------------


def _percentile(samples: list[float], pct: float) -> float:
    if not samples:
        return 0.0
    s = sorted(samples)
    k = int(round((pct / 100.0) * (len(s) - 1)))
    return s[k]


def _parse_capacity_overrides() -> dict[str, int]:
    raw = os.getenv("GREENSHIFT_CAPACITY", "").strip()
    if not raw:
        return {}
    out: dict[str, int] = {}
    for part in raw.split(","):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        try:
            out[k.strip()] = max(1, int(v.strip()))
        except ValueError:
            continue
    return out


def _config_for(region: str, capacity_overrides: dict[str, int]) -> RegionConfig:
    persona = _REGION_PERSONALITY.get(region, {})
    cfg = RegionConfig(
        capacity=int(persona.get("capacity", _DEFAULT_CAPACITY)),
        base_latency_ms=float(persona.get("base_latency_ms", _DEFAULT_BASE_LATENCY_MS)),
        jitter_ms=float(persona.get("jitter_ms", _DEFAULT_JITTER_MS)),
        error_rate=float(persona.get("error_rate", _DEFAULT_ERROR_RATE)),
    )
    if region in capacity_overrides:
        cfg.capacity = capacity_overrides[region]
    return cfg


def _sample_runtime_s(cfg: RegionConfig) -> float:
    """Service-time distribution for a single job on this region.

    Models reality the way the medium article suggested: a baseline that
    matters, plus jitter so connection-pool / queueing dynamics show up.
    """
    base = cfg.base_latency_ms / 1000.0
    jitter = random.uniform(0.0, cfg.jitter_ms / 1000.0)
    # Add a small uniform "fat tail" component so p95 differs from p50.
    if random.random() < 0.05:
        jitter *= 3.0
    sim_floor = random.uniform(_DEFAULT_RUNTIME_MIN_S, _DEFAULT_RUNTIME_MAX_S)
    # The simulated wall-clock occupancy is dominated by the demo cadence
    # floor so the LB dashboard sees saturation; the real latency component
    # piggybacks on top.
    return sim_floor + base + jitter


# -- core --------------------------------------------------------------------


class _LoadTracker:
    def __init__(self) -> None:
        self._state: dict[str, _RegionState] = {}
        self._lock = asyncio.Lock()
        self._sample_capacity = 200  # rolling window per region

    async def configure(self, regions: Iterable[str]) -> None:
        """Idempotently register regions. Safe to call repeatedly."""
        async with self._lock:
            overrides = _parse_capacity_overrides()
            for code in regions:
                if code in self._state:
                    continue
                self._state[code] = _RegionState(cfg=_config_for(code, overrides))

    async def utilization_map(self, regions: Iterable[str]) -> dict[str, float]:
        await self.configure(regions)
        async with self._lock:
            return {
                code: (st.active / st.cfg.capacity) if st.cfg.capacity else 1.0
                for code, st in self._state.items()
            }

    async def record(self, region: str) -> AssignmentOutcome:
        """Try to take a slot in ``region``.

        Returns an outcome the caller can surface. The slot is auto-released
        after a service-time sample drawn from the region's distribution.
        """
        await self.configure([region])
        async with self._lock:
            st = self._state[region]
            # Hard capacity check — a real LB won't dispatch to a saturated server.
            if st.active >= st.cfg.capacity:
                st.total_rejected += 1
                return AssignmentOutcome(
                    accepted=False, rejected=True, region=region,
                )
            runtime_s = _sample_runtime_s(st.cfg)
            # Chaos: 1-in-N completions return an error (still occupies the slot).
            failed = random.random() < st.cfg.error_rate
            st.active += 1
            st.total_accepted += 1
            latency_ms = runtime_s * 1000.0
            st.latency_samples_ms.append(latency_ms)
            if len(st.latency_samples_ms) > self._sample_capacity:
                st.latency_samples_ms = st.latency_samples_ms[-self._sample_capacity :]

        loop = asyncio.get_event_loop()
        loop.call_later(
            runtime_s,
            lambda r=region, f=failed: asyncio.create_task(self._release(r, f)),
        )
        return AssignmentOutcome(
            accepted=True,
            failed=failed,
            latency_ms=latency_ms,
            region=region,
        )

    async def _release(self, region: str, failed: bool) -> None:
        async with self._lock:
            st = self._state.get(region)
            if st is None:
                return
            if st.active > 0:
                st.active -= 1
            if failed:
                st.total_failed += 1
            else:
                st.total_completed += 1

    async def snapshot(self) -> list[LoadSnapshot]:
        async with self._lock:
            return [
                LoadSnapshot(
                    region=code,
                    active=st.active,
                    capacity=st.cfg.capacity,
                    utilization=(st.active / st.cfg.capacity) if st.cfg.capacity else 1.0,
                    total_accepted=st.total_accepted,
                    total_completed=st.total_completed,
                    total_failed=st.total_failed,
                    total_rejected=st.total_rejected,
                    p50_latency_ms=_percentile(st.latency_samples_ms, 50),
                    p95_latency_ms=_percentile(st.latency_samples_ms, 95),
                    base_latency_ms=st.cfg.base_latency_ms,
                    error_rate=st.cfg.error_rate,
                )
                for code, st in sorted(self._state.items())
            ]


_TRACKER = _LoadTracker()


# -- module-level facade -----------------------------------------------------


async def configure(regions: Iterable[str]) -> None:
    await _TRACKER.configure(regions)


async def utilization_map(regions: Iterable[str]) -> dict[str, float]:
    return await _TRACKER.utilization_map(regions)


async def record_assignment(region: str) -> AssignmentOutcome:
    return await _TRACKER.record(region)


async def snapshot() -> list[LoadSnapshot]:
    return await _TRACKER.snapshot()
