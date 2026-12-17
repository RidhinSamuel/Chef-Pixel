"""Orchestration (ticket T15).

TODO(T15): Phase A (parallel extraction) and Phase B (sequential decisions, drafts, result
lines), the global deadline and per-email error isolation (ARCHITECTURE sections 4 and 9).
Until T15 exists this stub only reads the settings and exits 0 without writing anything.
"""
from __future__ import annotations

import logging

from .config import get_settings

log = logging.getLogger(__name__)


def main() -> int:
    settings = get_settings()
    log.info("runner not implemented yet (T15); inbox=%s output=%s", bool(settings.inbox_dir), bool(settings.output_file))
    return 0
