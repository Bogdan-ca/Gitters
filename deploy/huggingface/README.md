---
title: GreenShift
emoji: 🌱
colorFrom: green
colorTo: blue
sdk: docker
app_port: 7860
pinned: false
---

# GreenShift

Carbon-aware compute scheduler. FastAPI backend + Streamlit control room running
in a single container on Hugging Face Spaces.

The dashboard hits the API at `127.0.0.1:8000` inside the container; the public
port is `7860` (Streamlit). All adapters silent-skip without keys, so the
no-auth Tier-1 sources (Energy-Charts, NESO, Open-Meteo, etc.) carry the demo.
