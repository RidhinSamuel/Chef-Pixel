"""When an extraction can be trusted (ARCHITECTURE section 8, ticket T09).

``validate(doc, raw_text, ocr=False) -> (ok, problems)``:
- required fields by document type (invoice and credit note: number, date, currency, at least one
  line, totals; other: nothing);
- anti-hallucination: the invoice number, the PO and every amount, quantity and price literally
  appear in ``raw_text`` (after normalising number formats; references compared without spaces and
  case, and with O/0, I/1, S/5 folded when the document was OCR'd);
- ``money.totals_ok`` (per-line method, exact to the cent);
- dates valid, due date not before the invoice date;
- currency is a 3-letter code.
Problems are short texts without personal data.
"""
from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from typing import Any

from . import money
from .facts import MAX_TEXT, amounts_in, ocr_ref_key, ref_key
from .models import ExtractedDoc
from .normalize import parse_amount, parse_price, strip_invisible

__all__ = ["validate", "printed_numbers", "ref_printed"]

def printed_numbers(raw_text: str) -> set[Decimal]:
    """Every value a number printed in ``raw_text`` can be read as (all separator conventions),
    as absolute values. Spaces inside a number are thousands separators only in ``d ddd`` groups."""
    out: set[Decimal] = set()
    text = strip_invisible(raw_text or "")[:MAX_TEXT]
    toks: set[str] = set(amounts_in_all(text))
    for tok in toks:
        for h in (None, "fr", "en"):
            for fn in (parse_amount, parse_price):
                v = fn(tok, h)
                if v is not None:
                    out.add(abs(v).normalize())
    return out


def amounts_in_all(text: str) -> list[str]:
    toks: list[str] = []
    for line in text.split("\n")[:5000]:
        toks.extend(amounts_in(line))
        # Plain digit groups too (quantities next to letters, "x3", "Qty3").
        toks.extend(re.findall(r"\d+(?:[.,]\d+)?", line[:2000]))
    return toks


def _num_printed(value: Decimal | None, printed: set[Decimal]) -> bool:
    if value is None:
        return True
    # normalize(): "185.0" and "185.00" are the same printed number.
    return abs(value).normalize() in printed


def ref_printed(ref: str | None, raw_text: str, ocr: bool = False) -> bool:
    if not ref:
        return True
    key = ref_key(ref)
    if not key:
        return False
    compact = re.sub(r"[\s\-_./]", "", strip_invisible(raw_text or "")[:MAX_TEXT]).upper()
    if key in compact:
        return True
    if ocr:
        return ocr_ref_key(ref) in compact.translate(str.maketrans({"O": "0", "I": "1", "L": "1", "|": "1",
                                                                    "!": "1", "S": "5"}))
    return False


def _iso(value: Any) -> date | None:
    if isinstance(value, date):
        return value
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            return None
    return None


def validate(doc: ExtractedDoc, raw_text: str, ocr: bool | None = None) -> tuple[bool, list[str]]:
    """``(ok, problems)``. Never raises."""
    try:
        return _validate(doc, raw_text, doc.ocr_used if ocr is None else ocr)
    except Exception as exc:  # noqa: BLE001
        return False, [f"validation error: {type(exc).__name__}"]


def _validate(doc: ExtractedDoc, raw_text: str, ocr: bool) -> tuple[bool, list[str]]:
    problems: list[str] = []
    if doc.doc_type not in ("invoice", "credit_note"):
        return True, []
    if not doc.invoice_number:
        problems.append("no invoice number")
    if not doc.invoice_date:
        problems.append("no invoice date")
    if not doc.currency:
        problems.append("no currency")
    elif not re.fullmatch(r"[A-Z]{3}", doc.currency):
        problems.append("currency is not a 3-letter code")
    if not doc.lines:
        problems.append("no invoice lines")
    if doc.total is None:
        problems.append("no total")

    d1, d2 = _iso(doc.invoice_date), _iso(doc.due_date)
    if doc.invoice_date and d1 is None:
        problems.append("invoice date is not a valid date")
    if doc.due_date and d2 is None:
        problems.append("due date is not a valid date")
    if d1 and d2 and d2 < d1:
        problems.append("due date is before the invoice date")

    if not ref_printed(doc.invoice_number, raw_text, ocr):
        problems.append("invoice number not found in the document")
    if not ref_printed(doc.po, raw_text, ocr):
        problems.append("purchase order not found in the document")
    printed = printed_numbers(raw_text)
    mixed_rates = len({l.tax_rate for l in doc.lines if l.tax_rate is not None}) > 1
    for name in ("untaxed", "tax", "total"):
        if name == "tax" and mixed_rates:
            continue  # the sum of several printed tax rows; checked by totals_ok below
        if not _num_printed(getattr(doc, name), printed):
            problems.append(f"{name} not found in the document")
    for i, line in enumerate(doc.lines, 1):
        if not isinstance(line.qty, Decimal) or not isinstance(line.unit_price, Decimal):
            problems.append(f"line {i}: quantity or price missing")
            continue
        for what, v in (("quantity", line.qty), ("unit price", line.unit_price), ("total", line.line_total)):
            if not _num_printed(v, printed):
                problems.append(f"line {i}: {what} not found in the document")
        if not (line.description or "").strip():
            problems.append(f"line {i}: no description")
    if doc.lines and doc.total is not None:
        # No rate printed anywhere ("Tax 250.00" only): use the one known VAT rate that reproduces
        # the printed tax exactly with the per-line method; it then goes on the draft lines.
        if doc.tax_rate is None and all(l.tax_rate is None for l in doc.lines) \
                and doc.tax is not None and money.round2(doc.tax) != 0:
            inferred = money.infer_rate(doc)
            if inferred is not None:
                doc.tax_rate = inferred
                note = f"tax rate {inferred}% inferred: the only VAT rate that gives the printed tax"
                if note not in doc.notes:
                    doc.notes.append(note)
        ok, why = money.totals_ok(doc)
        if not ok:
            problems.append(f"totals: {why}")
    return not problems, problems
