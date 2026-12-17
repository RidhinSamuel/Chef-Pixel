"""Shared helpers for the phase 3 tests (no model, no network)."""
from __future__ import annotations

import json
from decimal import Decimal as D
from functools import lru_cache
from pathlib import Path

from agent import ingest, text_extract
from agent.models import Document, Email, ExtractedDoc, Line, SecuritySignals

ROOT = Path(__file__).resolve().parent.parent
SEED = json.loads((ROOT / "mock_erp" / "seed.json").read_text())
EXPECTED = {json.loads(l)["id"]: json.loads(l) for l in (ROOT / "inbox" / "expected.jsonl").read_text().splitlines() if l.strip()}


@lru_cache(maxsize=None)
def sample(email_id: str):
    for client, path in ingest.list_emails(ROOT / "inbox"):
        if Path(path).stem == email_id:
            em = ingest.parse_email(client, path)
            return em, text_extract.extract_documents(em)
    raise KeyError(email_id)


def body_email(text: str, *, client="nord", eid="T1", subject="Facture", sender="oliver.garnier@aciers.example",
               hidden="") -> tuple[Email, list[Document]]:
    em = Email(id=eid, client=client, path="", subject=subject, from_addr=sender, text_body=text,
               html_hidden_text=hidden)
    return em, text_extract.extract_documents(em)


def doc_email(text: str, *, hidden="", metadata=None, ocr=False, body="Bonjour, ci-joint notre facture.",
              client="nord", eid="T1") -> tuple[Email, list[Document]]:
    em = Email(id=eid, client=client, path="", subject="Facture", from_addr="oliver.garnier@aciers.example",
               text_body=body)
    docs = [Document(source="body", visible_text=body),
            Document(source="pdf:f.pdf", visible_text=text, hidden_text=hidden, metadata=metadata or {}, pages=1,
                     ocr_used=ocr)]
    return em, docs


def vendor(client: str, vid: int) -> dict:
    return next(v for v in SEED[client]["vendors"] if v["id"] == vid)


def invoice(**kw) -> ExtractedDoc:
    base = dict(doc_type="invoice", invoice_number="F1", invoice_date="2026-12-01", due_date="2026-12-31",
                currency="EUR", po="PN01009",
                lines=[Line("Steel sheet 2mm", D("7"), D("48.5"), None, D("339.50")),
                       Line("Pallet transport", D("7"), D("185.0"), None, D("1295.00"))],
                untaxed=D("1634.50"), tax=D("326.90"), total=D("1961.40"), tax_rate=D("20"),
                validated=True, confidence=1.0)
    base.update(kw)
    return ExtractedDoc(**base)


class FakeErp:
    """In-memory ERP with the allow-listed calls only; records create_draft calls."""

    def __init__(self, client_data=None, iban_match=True, fail=()):
        self.data = json.loads(json.dumps(client_data or SEED))
        self.iban_match = iban_match
        self.fail = set(fail)
        self.created: list[tuple[str, dict]] = []
        self.create_draft_max_seconds = 60.0

    def _maybe_fail(self, name):
        if name in self.fail:
            from agent.erp import ErpError
            raise ErpError(f"{name} down")

    def vendors(self, client):
        self._maybe_fail("vendors")
        return [dict(v) for v in self.data[client]["vendors"]]

    def purchase_orders(self, client, vendor_id=None, ref=None):
        self._maybe_fail("purchase_orders")
        return [p for p in self.data[client]["purchase_orders"]
                if (vendor_id is None or p["vendor_id"] == vendor_id) and (ref is None or p["ref"] == ref)]

    def bills(self, client, vendor_id=None, number=None):
        self._maybe_fail("bills")
        return [b for b in self.data[client]["bills"]
                if (vendor_id is None or b["vendor_id"] == vendor_id) and (number is None or b["number"] == number)]

    def check_iban(self, client, vendor_id, iban):
        if self.iban_match is None:
            return None
        v = next(v for v in self.data[client]["vendors"] if v["id"] == vendor_id)
        return bool(v.get("iban")) and v["iban"].replace(" ", "") == iban if self.iban_match else False

    def create_draft(self, client, payload):
        self._maybe_fail("create_draft")
        self.created.append((client, payload))
        bid = 7000 + len(self.created)
        self.data[client]["bills"].append({"id": bid, "vendor_id": payload["vendor_id"],
                                           "number": payload["invoice_number"], "state": "draft"})
        return bid


SIG_OK = SecuritySignals()
