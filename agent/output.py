"""Result lines (T14): one JSON line per email, written and flushed as soon as it is known."""
from __future__ import annotations

import logging
import os
import threading
from typing import Any

from .models import Decision, Email, ExtractedDoc, Result

__all__ = ["ResultWriter", "build_result", "fallback_result", "DRAFT_FAILED_REASON"]

log = logging.getLogger(__name__)

DRAFT_FAILED_REASON = "Draft could not be created; please check."


class ResultWriter:
    """Thread-safe, at most one line per email id (the score matches by id alone)."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._lock = threading.RLock()
        self._ids: set[str] = set()
        d = os.path.dirname(os.path.abspath(path))
        os.makedirs(d, exist_ok=True)
        self._fh = open(path, "w", encoding="utf-8")

    @property
    def lock(self) -> threading.RLock:
        return self._lock

    def has(self, email_id: str) -> bool:
        with self._lock:
            return str(email_id) in self._ids

    def written(self) -> set[str]:
        with self._lock:
            return set(self._ids)

    def write(self, result: Result) -> bool:
        line = result.to_json_line()
        with self._lock:
            rid = str(result.id)
            if rid in self._ids:
                log.warning("second result line for one email id skipped")
                return False
            self._fh.write(line + "\n")
            self._fh.flush()
            try:
                os.fsync(self._fh.fileno())
            except OSError:
                pass
            self._ids.add(rid)
            return True

    def close(self) -> None:
        with self._lock:
            try:
                self._fh.close()
            except OSError:
                pass


def build_result(email: Email, extracted: ExtractedDoc | None, vendor: dict[str, Any] | None,
                 decision: Decision, bill_id: int | None) -> Result:
    ex = extracted or ExtractedDoc()
    dec = decision.decision
    reason = decision.reason
    if dec == "draft" and (isinstance(bill_id, bool) or not isinstance(bill_id, int)):
        dec, reason, bill_id = "review", DRAFT_FAILED_REASON, None
    if dec != "draft":
        bill_id = None
    vid = vendor.get("id") if isinstance(vendor, dict) else None
    other = ex.doc_type == "other"
    return Result(
        id=email.id, client=email.client, decision=dec, doc_type=ex.doc_type, reason=reason,
        vendor_id=vid if isinstance(vid, int) and not isinstance(vid, bool) else None,
        invoice_number=None if other else ex.invoice_number,
        invoice_date=None if other else ex.invoice_date,
        due_date=None if other else ex.due_date,
        currency=None if other else ex.currency,
        untaxed=None if other else ex.untaxed,
        tax=None if other else ex.tax,
        total=None if other else ex.total,
        po=None if other else ex.po,
        bill_id=bill_id,
        confidence=ex.confidence,
    )


def fallback_result(client: str, email_id: str, reason: str, doc_type: str = "other") -> Result:
    return Result(id=email_id, client=client, decision="review", doc_type=doc_type, reason=reason)
