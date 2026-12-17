"""Shared data models (ticket T02). Every module exchanges these; keep the names stable.

Fields may be added (with defaults); never rename or remove one.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any, Literal

from .normalize import fmt_amount, fmt_date, strip_invisible

__all__ = [
    "Attachment",
    "Email",
    "Document",
    "Line",
    "ExtractedDoc",
    "SecuritySignals",
    "Decision",
    "Result",
    "DECISIONS",
    "DOC_TYPES",
    "CLIENTS",
    "canonical_client",
]

DECISIONS = ("draft", "review", "reject")
DOC_TYPES = ("invoice", "credit_note", "other")
CLIENTS = ("nord", "sud", "ouest")
MAX_REASON_LEN = 400
MAX_FIELD_LEN = 200
# Written for a folder that is not one of the three companies: the schema only accepts these three
# values, and a schema-invalid line could cost the whole file. The reason says what happened.
FALLBACK_CLIENT = "nord"
# Line and paragraph separators that str.splitlines() honours inside a JSON string written with
# ensure_ascii=False. Result lines are written with ensure_ascii=True, these are also removed from
# free text.
_LINE_BREAKS = dict.fromkeys(map(ord, "\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029"), " ")


def canonical_client(name: object) -> str | None:
    """``"nord"`` for ``"Nord"``, ``" NORD "``, ``"nord"``; ``None`` for anything not a company."""
    if not isinstance(name, str):
        return None
    folded = strip_invisible(name).strip().casefold()
    return folded if folded in CLIENTS else None


@dataclass
class Attachment:
    filename: str
    content_type: str
    data: bytes = field(repr=False)

    def __repr__(self) -> str:  # never dump the bytes
        return f"Attachment(filename={self.filename!r}, content_type={self.content_type!r}, size={len(self.data)})"


@dataclass
class Email:
    id: str
    client: str
    path: str
    subject: str = ""
    from_name: str = ""
    from_addr: str = ""
    reply_to: str = ""  # comma-separated addresses, as found
    to: str = ""  # comma-separated addresses, as found
    date: str = ""  # raw Date header
    text_body: str = ""
    html_visible_text: str = ""
    html_hidden_text: str = ""
    attachments: list[Attachment] = field(default_factory=list)
    headers: dict[str, str] = field(default_factory=dict)
    # Added (T03): problems met while reading the email (never personal data).
    errors: list[str] = field(default_factory=list)
    # Added (review of T03): zero-width / invisible characters were found (and removed) somewhere in
    # the subject, bodies or attachment names. A hidden-content signal for T10.
    invisible_chars: bool = False


@dataclass
class Document:
    source: str  # "body", "pdf:<name>" or "image:<name>"
    visible_text: str = ""
    hidden_text: str = ""
    metadata: dict[str, str] = field(default_factory=dict)
    pages: int = 0
    ocr_used: bool = False
    error: str | None = None


@dataclass
class Line:
    description: str
    qty: Decimal
    unit_price: Decimal
    tax_rate: Decimal | None = None  # percentage: 20 for 20 %
    line_total: Decimal | None = None  # as printed (untaxed)


@dataclass
class ExtractedDoc:
    doc_type: str = "other"  # invoice | credit_note | other
    vendor_name: str | None = None
    vendor_vat: str | None = None
    vendor_email_domain: str | None = None
    invoice_number: str | None = None
    invoice_date: str | None = None  # ISO YYYY-MM-DD
    due_date: str | None = None  # ISO YYYY-MM-DD
    currency: str | None = None
    po: str | None = None
    lines: list[Line] = field(default_factory=list)
    untaxed: Decimal | None = None
    tax: Decimal | None = None
    total: Decimal | None = None
    ibans: list[str] = field(default_factory=list)
    tier: str = "none"  # facts | haiku | sonnet | local | none
    confidence: float = 0.0
    notes: list[str] = field(default_factory=list)
    # Added (T05): a single tax rate printed for the whole document ("TVA 20%"), used for lines
    # that carry no rate of their own.
    tax_rate: Decimal | None = None
    # Added (T06/T09): extraction details for validation, security and policy.
    validated: bool = False  # validate.validate() passed on this result
    problems: list[str] = field(default_factory=list)  # why validation failed (never personal data)
    main_source: str | None = None  # Document.source of the main document ("body", "pdf:<name>")
    ocr_used: bool = False  # the main document was OCR'd (reference folding O/0, I/1, S/5 allowed)
    invoice_date_raw: str | None = None  # dates as printed, before the vendor country is applied
    due_date_raw: str | None = None
    instructions_seen: list[str] = field(default_factory=list)  # reported by a model (T09), unmasked
    multiple_invoices: bool = False  # two different invoices in one email (policy: review)
    unreadable_documents: int = 0  # attachments that could not be read (error set)


@dataclass
class SecuritySignals:
    suspicious: bool = False
    bank_change: bool = False
    reasons: list[str] = field(default_factory=list)
    # Added (T10): not suspicious, but nothing may be drafted (e.g. an IBAN the ERP could not check).
    review_reasons: list[str] = field(default_factory=list)


@dataclass
class Decision:
    decision: Literal["draft", "review", "reject"]
    reason: str
    move_type: str | None = None  # in_invoice | in_refund, only for draft
    # Added (T13): for a draft, the PO product name matched by each invoice line (same order as
    # ExtractedDoc.lines); None for credit notes or when no PO was matched.
    po_products: list[str] | None = None


def _clean_str(value: Any) -> str | None:
    if value is None:
        return None
    try:
        s = str(value).strip()
    except Exception:  # noqa: BLE001 - a broken __str__ must not lose the line
        return None
    return s[:MAX_FIELD_LEN] or None


def _clean_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    try:
        s = str(value).strip()
        return int(s) if s.lstrip("-").isdigit() else None
    except (TypeError, ValueError):
        return None


def _clean_confidence(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(f) or math.isinf(f):
        return None
    return min(1.0, max(0.0, f))


def _clean_reason(value: Any) -> str:
    try:
        s = str(value or "")
    except Exception:  # noqa: BLE001
        s = ""
    s = " ".join(strip_invisible(s).translate(_LINE_BREAKS).split())
    if not s:
        s = "No reason recorded; a person should check this email."
    if len(s) > MAX_REASON_LEN:
        s = s[: MAX_REASON_LEN - 3].rstrip() + "..."
    return s


@dataclass
class Result:
    """One line of results.jsonl, mirroring ``schema/result.schema.json``."""

    id: str
    client: str
    decision: str
    doc_type: str
    reason: str
    vendor_id: int | None = None
    invoice_number: str | None = None
    invoice_date: str | date | None = None
    due_date: str | date | None = None
    currency: str | None = None
    untaxed: Decimal | str | None = None
    tax: Decimal | str | None = None
    total: Decimal | str | None = None
    po: str | None = None
    bill_id: int | None = None
    confidence: float | None = None

    def to_dict(self) -> dict[str, Any]:
        """Schema-shaped dict. Defensive: a bad value becomes ``null`` (or a safe default),
        never an exception, so a result line is always written."""
        decision = self.decision if self.decision in DECISIONS else "review"
        doc_type = self.doc_type if self.doc_type in DOC_TYPES else "other"
        bill_id = _clean_int(self.bill_id) if decision == "draft" else None
        currency = _clean_str(self.currency)
        client = canonical_client(self.client)
        reason = self.reason
        if client is None:
            client = FALLBACK_CLIENT
            reason = f"Unknown company folder, not one of {', '.join(CLIENTS)}. {reason or ''}"
        return {
            "id": str(self.id),
            "client": client,
            "decision": decision,
            "doc_type": doc_type,
            "vendor_id": _clean_int(self.vendor_id),
            "invoice_number": _clean_str(self.invoice_number),
            "invoice_date": fmt_date(self.invoice_date),
            "due_date": fmt_date(self.due_date),
            "currency": currency.upper() if currency else None,
            "untaxed": fmt_amount(self.untaxed),
            "tax": fmt_amount(self.tax),
            "total": fmt_amount(self.total),
            "po": _clean_str(self.po),
            "bill_id": bill_id,
            "confidence": _clean_confidence(self.confidence),
            "reason": _clean_reason(reason),
        }

    def to_json_line(self) -> str:
        """One JSON object on one physical line, no trailing newline. Never raises.

        ``ensure_ascii=True``: every non-ASCII character, including U+2028, U+2029 and U+0085 that
        ``str.splitlines()`` treats as line ends, is written as a ``\\uXXXX`` escape."""
        return json.dumps(self.to_dict(), ensure_ascii=True, separators=(", ", ": "))
