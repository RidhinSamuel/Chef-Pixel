"""Tester review, phase 2: T12 vendor resolution."""
from __future__ import annotations

import json
from email.message import EmailMessage

from tests.review._util import SEED

from agent import vendors  # noqa: E402
from agent.ingest import parse_email_bytes  # noqa: E402
from agent.models import ExtractedDoc  # noqa: E402
from agent.text_extract import extract_documents  # noqa: E402

NORD = json.loads(SEED.read_text())["nord"]["vendors"]


def _resolve(frm: str, body: str):
    m = EmailMessage()
    m["From"] = frm
    m["To"] = "compta@atelier-nord.example"
    m["Subject"] = "Invoice"
    m.set_content(body)
    em = parse_email_bytes(m.as_bytes(), email_id="V1", client="nord")
    return vendors.resolve_ex("nord", em, ExtractedDoc(), NORD, extract_documents(em))


def test_us_ein_printed_in_its_usual_form_matches_the_vendor():
    # The ERP stores "US-EIN-04-1234567"; US invoices usually print "EIN: 04-1234567".
    r = _resolve("Accounts <ap@gsf-billing.com>", "GRANITE STATE FASTENERS INC\nEIN: 04-1234567\nInvoice INV-1\n")
    assert r.vendor is not None and r.vendor["id"] == 8, (r.how, r.notes)

