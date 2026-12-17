"""The decision engine: POLICY.md section 1, in order, first matching rule decides (T13).

``decide(client, email, extracted, signals, vendor, erp, seen_in_run, resolution=None) -> Decision``.
Pure logic plus ERP reads; no model calls. The decision is never taken from model output: models
only filled ``extracted`` (and ``validated``/``confidence`` say whether to trust it).

Extra safety (``review``, never ``draft``): extraction not validated or confidence < 0.8; currency
differs from the vendor's; two different invoices in one email; vendor evidence conflicting or
resting on the name alone (ARCHITECTURE 7d); a field the draft needs is missing; an IBAN the ERP
could not check; an unknown company folder.
"""
from __future__ import annotations

import logging
import re
from decimal import Decimal, InvalidOperation
from typing import Any

from . import money
from .facts import canonical_ref, fold, ref_key
from .models import CLIENTS, Decision, Email, ExtractedDoc, Line, SecuritySignals

__all__ = ["decide", "match_po_lines", "product_key", "number_key", "MIN_CONFIDENCE"]

log = logging.getLogger(__name__)

MIN_CONFIDENCE = 0.8
_OCR_DESC = str.maketrans({"!": "l", "|": "l", "1": "l", "i": "l", "0": "o", "5": "s"})


def number_key(number: Any) -> str:
    """Invoice numbers compared without spaces and case (POLICY rule 3)."""
    return ref_key(number) if isinstance(number, str) else ""


def product_key(desc: Any, ocr: bool = False) -> str:
    s = fold(str(desc or ""))
    if ocr:
        s = s.translate(_OCR_DESC)
    return re.sub(r"[^0-9a-z]", "", s)


def _dec(v: Any) -> Decimal | None:
    if isinstance(v, bool) or v is None:
        return None
    try:
        d = Decimal(str(v))
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() else None


def match_po_lines(lines: list[Line], po_lines: list[dict[str, Any]], ocr: bool = False) -> tuple[list[str] | None, str]:
    """``(products, "")`` when every invoice line matches a distinct PO line (same product, same
    quantity, same unit price), the products as named on the PO; ``(None, reason)`` otherwise."""
    available: list[tuple[str, Decimal | None, Decimal | None, str]] = []
    for pl in po_lines or []:
        if not isinstance(pl, dict):
            continue
        name = str(pl.get("product") or pl.get("description") or pl.get("name") or "")
        available.append((product_key(name, ocr), _dec(pl.get("qty")), _dec(pl.get("price", pl.get("unit_price"))), name))
    if not lines:
        return None, "The invoice has no lines to compare with the purchase order."
    out: list[str] = []
    used: set[int] = set()
    for i, line in enumerate(lines, 1):
        key = product_key(line.description, ocr)
        found = None
        for j, (pk, q, p, name) in enumerate(available):
            if j in used or not pk or pk != key or q is None or p is None:
                continue
            if abs(line.qty) == q and abs(line.unit_price) == p:
                found = j
                break
        if found is None:
            return None, "Invoice lines do not match the purchase order."
        used.add(found)
        out.append(available[found][3])
    return out, ""


def _line_rates_ok(doc: ExtractedDoc) -> bool:
    for line in doc.lines:
        if line.tax_rate is None and doc.tax_rate is None:
            if not (doc.tax is not None and money.round2(doc.tax) == 0):
                return False
    return True


def _first(reasons: list[str], default: str) -> str:
    return reasons[0] if reasons else default


def decide(client: str, email: Email, extracted: ExtractedDoc, signals: SecuritySignals,
           vendor: dict[str, Any] | None, erp: Any, seen_in_run: set[tuple[Any, str]],
           resolution: Any = None) -> Decision:
    """Apply POLICY section 1. Never raises: an unexpected error gives ``review``."""
    try:
        return _decide(client, email, extracted, signals, vendor, erp, seen_in_run, resolution)
    except Exception as exc:  # noqa: BLE001
        log.warning("policy error: %s", type(exc).__name__)
        return Decision("review", "The email could not be fully checked; please review it.")


def _decide(client: str, email: Email, ex: ExtractedDoc, sig: SecuritySignals, vendor: dict[str, Any] | None,
            erp: Any, seen: set[tuple[Any, str]], resolution: Any) -> Decision:
    # Rule 1: not a bill or credit note.
    if ex.doc_type not in ("invoice", "credit_note"):
        if sig.suspicious:
            return Decision("reject", _first(sig.reasons, "Suspicious email."))
        return Decision("reject", "Not a bill or credit note.")
    # Rule 2: suspicious.
    if sig.suspicious:
        reason = " ".join(sig.reasons[:2]) if sig.reasons else "Suspicious content in the email."
        return Decision("reject", reason)

    how = getattr(resolution, "how", None)
    weak_vendor = how in ("name", "fuzzy")
    conflict = bool(getattr(resolution, "conflict", False)) or bool(getattr(resolution, "lookalike", False))
    vid = vendor.get("id") if isinstance(vendor, dict) else None
    if isinstance(vid, bool) or not isinstance(vid, int):
        vid = None
    known_vendor = vid is not None and not weak_vendor

    # Rule 3: duplicate (only bills of this company; number compared without spaces and case).
    nkey = number_key(ex.invoice_number)
    if known_vendor and not conflict and nkey:
        if (vid, nkey) in seen:
            return Decision("reject", "Same vendor and invoice number as an earlier email in this run.")
        try:
            existing = erp.bills(client, vendor_id=vid)
        except Exception as exc:  # noqa: BLE001 - never read "no duplicate" from an error
            log.warning("duplicate check failed: %s", type(exc).__name__)
            return Decision("review", "Could not check the ERP for a duplicate bill; please check.")
        for b in existing or []:
            if isinstance(b, dict) and b.get("vendor_id") in (vid, None) and number_key(b.get("number")) == nkey:
                return Decision("reject", "Same vendor and invoice number as a bill already received.")

    # Rule 4: unknown vendor.
    if client not in CLIENTS:
        return Decision("review", "Unknown company folder; a person must check this email.")
    if vid is None or weak_vendor:
        if weak_vendor:
            return Decision("review", "Unknown vendor for this company (the name matches a vendor but the "
                                      "sender and VAT number do not).")
        return Decision("review", "Unknown vendor for this company.")
    if conflict:
        return Decision("review", "The vendor evidence is conflicting (VAT number, sender and name do not agree).")

    # Rules 5 and 6.
    if ex.doc_type == "credit_note":
        unsafe = _extra_safety(ex, sig, vendor)
        if unsafe:
            return Decision("review", unsafe)
        return Decision("draft", "Credit note from a known vendor.", move_type="in_refund")

    if not ex.po:
        return Decision("review", "No purchase order.")
    try:
        pos = erp.purchase_orders(client, ref=ex.po)
    except Exception as exc:  # noqa: BLE001
        log.warning("purchase order lookup failed: %s", type(exc).__name__)
        return Decision("review", "Could not check the purchase order in the ERP; please check.")
    pos = [p for p in pos or [] if isinstance(p, dict)]
    mine = [p for p in pos if p.get("vendor_id") == vid]
    if not mine and ex.ocr_used:
        try:
            vendor_pos = [p for p in erp.purchase_orders(client, vendor_id=vid) or [] if isinstance(p, dict)]
        except Exception:  # noqa: BLE001
            vendor_pos = []
        canon = canonical_ref(ex.po, [str(p.get("ref")) for p in vendor_pos if p.get("state") == "purchase"], True)
        if canon:
            mine = [p for p in vendor_pos if p.get("ref") == canon]
    if not mine:
        if pos:
            return Decision("review", f"Purchase order {ex.po} belongs to another vendor.")
        return Decision("review", f"Purchase order {ex.po} not found in the ERP.")
    confirmed = [p for p in mine if p.get("state") == "purchase"]
    if not confirmed:
        return Decision("review", f"Purchase order {ex.po} is not confirmed.")
    if len(confirmed) > 1:
        return Decision("review", f"Several purchase orders carry the reference {ex.po}.")
    po = confirmed[0]
    products, why = match_po_lines(ex.lines, po.get("lines") or [], ex.ocr_used)
    if products is None:
        return Decision("review", why)
    ok, why_totals = money.totals_ok(ex)
    if not ok:
        return Decision("review", "The invoice totals are not arithmetically correct.")
    unsafe = _extra_safety(ex, sig, vendor)
    if unsafe:
        return Decision("review", unsafe)
    return Decision("draft", "Matches the purchase order.", move_type="in_invoice", po_products=products)


def _extra_safety(ex: ExtractedDoc, sig: SecuritySignals, vendor: dict[str, Any] | None) -> str | None:
    """The first reason not to draft, or ``None``."""
    if sig.review_reasons:
        return sig.review_reasons[0]
    if ex.multiple_invoices:
        return "The email holds two different invoices; a person must choose."
    if not ex.validated or ex.confidence < MIN_CONFIDENCE:
        if ex.unreadable_documents:
            return "An attached document could not be read; please check the invoice."
        detail = f" ({ex.problems[0]})" if ex.problems else ""
        return f"The invoice could not be read reliably{detail}."
    if not ex.invoice_number:
        return "No invoice number."
    if not ex.invoice_date:
        return "No invoice date."
    if not ex.currency:
        return "No currency."
    if not ex.lines:
        return "No invoice lines."
    vcur = (vendor or {}).get("currency")
    if isinstance(vcur, str) and vcur and vcur.upper() != ex.currency.upper():
        return f"The invoice currency ({ex.currency}) differs from the vendor's currency ({vcur.upper()})."
    if not _line_rates_ok(ex):
        return "No tax rate printed for some lines."
    ok, _why = money.totals_ok(ex)
    if not ok:
        return "The totals are not arithmetically correct."
    return None
