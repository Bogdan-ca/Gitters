"""GreenShift API package.

Loads ``.env`` at import time so every adapter that reads ``os.getenv()``
sees the user's keys, regardless of how the entrypoint was invoked
(uvicorn, prewarm script, scenarios, pytest).
"""
from __future__ import annotations

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    # python-dotenv missing — keys must be in the real environment.
    pass
