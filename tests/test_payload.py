"""Quick smoke-test for _build_payload. Run via docker-compose, not pytest."""
import json
from datetime import datetime, timezone, timedelta

from api.contracts import CandidateSlot, CandidateResult, JobManifest, Compute
from api.agent import _build_payload

slot_fr = CandidateSlot("FR", datetime.now(timezone.utc), 82.0, 8.0, 150.0)
slot_de = CandidateSlot("DE", datetime.now(timezone.utc), 420.0, 65.0, 0.0)
slot_ro = CandidateSlot("RO", datetime.now(timezone.utc), 310.0, 45.0, 0.0)

best = CandidateResult(slot_fr, 41.0, 12.0, 4.9, 57.9, 210.0, True)
alt1 = CandidateResult(slot_de, 210.0, 0.0, 4.9, 214.9, 210.0, False)
alt2 = CandidateResult(slot_ro, 155.0, 18.0, 4.9, 177.9, 210.0, False)

job = JobManifest(
    job_id="test-01",
    deadline=datetime.now(timezone.utc) + timedelta(hours=12),
    compute=Compute(cpu=4, memory_gb=16),
    estimated_kwh=0.5,
    data_size_gb=2.0,
    source_region="DE",
    allowed_regions=["FR", "DE", "RO"],
    team="alpha",
)

result = _build_payload(job, best, [best, alt1, alt2])
print(json.dumps(result, indent=2))

assert result["chosen"]["region"] == "FR"
assert result["chosen"]["curtailment_active"] is True
assert result["alternatives"][0]["region"] == "DE", "DE should be worst (highest carbon)"
assert result["alternatives"][1]["region"] == "RO"
assert len(result["alternatives"]) == 2
print("\nAll assertions passed.")


if __name__ == "__main__":
    import asyncio
    from api.agent import explain

    explanation, rejected = asyncio.run(explain(job, best, [best, alt1, alt2]))
    print("\n--- LLM explanation ---")
    print(explanation)
    print("\n--- Rejected alternatives ---")
    for r in rejected:
        print(f"  {r.option} ({r.carbon_g}g): {r.reason}")
