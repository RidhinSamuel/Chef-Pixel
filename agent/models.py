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

from .normalize import fmt_amount, fmt_date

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
]

DECISIONS = ("draft", "review", "reject")
DOC_TYPES = ("invoice", "credit_note", "other")
CLIENTS = ("nord", "sud", "ouest")
MAX_REASON_LEN = 400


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


@dataclass
class SecuritySignals:
    suspicious: bool = False
    bank_change: bool = False
    reasons: list[str] = field(default_factory=list)


@dataclass
class Decision:
    decision: Literal["draft", "review", "reject"]
    reason: str
    move_type: str | None = None  # in_invoice | in_refund, only for draft


def _clean_str(value: Any) -> str | None:
    if value is None:
        return None
    s = str(value).strip()
    return s or None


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
    s = " ".join(str(value or "").split())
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
        return {
            "id": str(self.id),
            "client": str(self.client),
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
            "reason": _clean_reason(self.reason),
        }

    def to_json_line(self) -> str:
        """One JSON object, no trailing newline."""
        return json.dumps(self.to_dict(), ensure_ascii=False, separators=(", ", ": "))
