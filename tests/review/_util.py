"""Helpers for the tester's review suite (kept apart from the developer's tests)."""
from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "eval") not in sys.path:
    sys.path.insert(0, str(ROOT / "eval"))

INBOX = ROOT / "inbox"
SCHEMA = ROOT / "schema" / "result.schema.json"
SEED = ROOT / "mock_erp" / "seed.json"


def timed(fn, *args, **kwargs):
    t = time.perf_counter()
    out = fn(*args, **kwargs)
    return out, time.perf_counter() - t
