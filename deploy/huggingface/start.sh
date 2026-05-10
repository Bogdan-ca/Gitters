#!/usr/bin/env bash
# HF Spaces single-container boot: init DB, start API, then Streamlit on $PORT.
set -euo pipefail

: "${PORT:=7860}"
: "${GREENSHIFT_DB:=/data/greenshift.db}"
: "${GREENSHIFT_API:=http://127.0.0.1:8000}"

mkdir -p "$(dirname "$GREENSHIFT_DB")" || true

echo "[start] init_db"
python scripts/init_db.py

echo "[start] seed_decisions (best-effort, LLM-disabled to avoid boot-time API spend)"
# Smaller seed than dev: HF free-tier egress means each pair fans out to
# ~40 adapters and a few hundred HTTP calls, so 200 pairs took 5 min.
# 60 pairs gives the dashboard enough history without delaying boot.
GREENSHIFT_DISABLE_LLM=1 python scripts/seed_decisions.py --pairs 60 \
  || echo "[start] seed_decisions failed — continuing"

echo "[start] uvicorn :8000 (background)"
uvicorn api.main:app --host 127.0.0.1 --port 8000 --log-level warning &
API_PID=$!

cleanup() { kill "$API_PID" 2>/dev/null || true; }
trap cleanup EXIT INT TERM

echo "[start] waiting for /healthz"
for i in $(seq 1 40); do
  if curl -fsS "$GREENSHIFT_API/healthz" >/dev/null 2>&1; then
    echo "[start] api healthy"
    break
  fi
  sleep 0.5
done

# Auto-start the in-process simulator so the live feed gets fresh paired
# decisions every few seconds. Without this the dashboard's "X seconds
# ago" labels keep showing the boot-time seeded pairs and never advance.
echo "[start] kicking off /simulation/start (interval=12s)"
(
  curl -fsS -X POST "$GREENSHIFT_API/simulation/start?interval_s=12" \
    >/dev/null 2>&1 \
    && echo "[start] simulator running" \
    || echo "[start] simulator start failed — feed will only show seeded pairs"
) &

# Pre-warm /sustainability in the background. The endpoint fans out to ~40
# upstream adapters (Eurostat, Ember, WRI, Boavizta, …) and on HF Spaces'
# egress IPs the cold call can take 60–90 s — long enough for the
# dashboard's own fetch to time out. Kicking it off here means by the
# time the user clicks the Sustainability tab the in-process API cache
# is warm and the dashboard fetch completes in <1 s.
echo "[start] pre-warming /sustainability in background (best-effort)"
(
  curl -fsS --max-time 120 "$GREENSHIFT_API/sustainability" >/dev/null 2>&1 \
    && echo "[start] sustainability cache warm" \
    || echo "[start] sustainability pre-warm timed out — dashboard will retry"
) &

# Pre-warm /live too — it's faster (10 s timeout) but the same logic applies.
(
  curl -fsS --max-time 30 "$GREENSHIFT_API/live" >/dev/null 2>&1 || true
) &

echo "[start] streamlit :$PORT"
exec streamlit run dashboard/app.py \
  --server.port="$PORT" \
  --server.address=0.0.0.0 \
  --server.headless=true \
  --browser.gatherUsageStats=false
