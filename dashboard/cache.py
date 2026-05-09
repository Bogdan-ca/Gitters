"""Persistent disk cache for backend snapshots.

Streamlit's ``@st.cache_data`` is in-process only and returns ``None`` when
an upstream call fails or times out, so the dashboard flashes the
"no data yet" warning whenever the API hiccups or the server restarts.

This module persists the most recent successful payload per key under a
tempdir and the dashboard uses it as a stale-while-revalidate buffer: if
a fresh fetch fails, the previously seen payload is served and the UI
flags it as stale rather than going blank.
"""
from __future__ import annotations

import json
import tempfile
import time
from pathlib import Path
from typing import Any

CACHE_DIR = Path(tempfile.gettempdir()) / "greenshift-dashboard-cache"


def _path(key: str) -> Path:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    return CACHE_DIR / f"{key}.json"


def save(key: str, data: Any) -> None:
    try:
        _path(key).write_text(json.dumps({"data": data, "saved_at": time.time()}))
    except (OSError, TypeError):
        pass


def load(key: str) -> tuple[Any, float] | None:
    """Return ``(data, age_seconds)`` for the cached payload, or ``None``."""
    p = _path(key)
    if not p.exists():
        return None
    try:
        payload = json.loads(p.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    saved_at = payload.get("saved_at", 0)
    return payload.get("data"), max(0.0, time.time() - saved_at)
