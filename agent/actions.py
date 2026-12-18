"""Draft creation (T14). The ONLY caller of ``erp.create_draft`` in the codebase.

``create_if_draft`` returns the ERP bill id, or ``None`` when nothing was (or could be) created.
It does nothing unless ``decision.decision == "draft"``.
"""
from __future__ import annotations

import logging
from decimal import Decimal
from typing import Any

from .models import Decision, ExtractedDoc

__all__ = ["create_if_draft", "build_payload", "draft_seconds_needed"]

log = logging.getLogger(__name__)


def _rate(line_rate: Decimal | None, ex: ExtractedDoc) -> Decimal | None:
    if line_rate is not None:
        return line_rate
    if ex.tax_rate is not None:
        return ex.tax_rate
    if ex.tax is not None and ex.tax == 0:
        return Decimal(0)
    return None


def build_payload(email_id: str, decision: Decision, ex: ExtractedDoc, vendor: dict[str, Any]) -> dict[str, Any]:
    """The draft body (ARCHITECTURE section 6). Raises ValueError when a needed value is missing."""
    vid = vendor.get("id") if isinstance(vendor, dict) else None
    if isinstance(vid, bool) or not isinstance(vid, int):
        raise ValueError("no vendor id")
    if decision.move_type not in ("in_invoice", "in_refund"):
        raise ValueError("no move type")
    if not ex.invoice_number or not ex.invoice_date or not ex.currency or not ex.lines:
        raise ValueError("missing field for the draft")
    products = decision.po_products if decision.po_products and len(decision.po_products) == len(ex.lines) else None
    lines = []
    for i, ln in enumerate(ex.lines):
        rate = _rate(ln.tax_rate, ex)
        if rate is None or rate < 0 or rate > 100:
            raise ValueError("line without a tax rate")
        desc = products[i] if products else (ln.description or "").strip()
        if not desc:
            raise ValueError("line without a description")
        # Credit notes: positive quantities and prices even when printed negative.
        lines.append({"description": desc[:200], "qty": abs(ln.qty), "unit_price": abs(ln.unit_price),
                      "tax_rate": rate})
    return {
        "vendor_id": vid,
        "move_type": decision.move_type,
        "invoice_number": ex.invoice_number.strip(),
        "invoice_date": ex.invoice_date,
        "due_date": ex.due_date,
        "currency": ex.currency.upper(),
        "po": ex.po if decision.move_type == "in_invoice" else (ex.po or None),
        "lines": lines,
        "source_email": email_id,
    }


def draft_seconds_needed(erp: Any) -> float:
    """Worst-case duration of one draft creation (the runner never starts one with less left)."""
    from .erp import CREATE_DRAFT_MAX_SECONDS

    v = getattr(erp, "create_draft_max_seconds", CREATE_DRAFT_MAX_SECONDS)
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else CREATE_DRAFT_MAX_SECONDS


def create_if_draft(client: str, email_id: str, decision: Decision, extracted: ExtractedDoc,
                    vendor: dict[str, Any] | None, erp: Any) -> int | None:
    # Only a real Decision object from policy.decide authorises a draft; a bare string (for example
    # one copied from model output) or anything else is refused without raising.
    if not isinstance(decision, Decision) or decision.decision != "draft":
        return None
    try:
        payload = build_payload(email_id, decision, extracted, vendor or {})
    except (ValueError, TypeError, AttributeError) as exc:
        log.warning("draft not created for %s: %s", email_id, exc)
        return None
    try:
        bill_id = erp.create_draft(client, payload)
    except Exception as exc:  # noqa: BLE001 - creation failed: the runner writes review
        log.warning("draft creation failed for %s: %s", email_id, type(exc).__name__)
        return None
    if isinstance(bill_id, bool) or not isinstance(bill_id, int):
        return None
    return bill_id
