"""Two rules that turn safe-but-unvalidated invoices into drafts (see NOTES.md):

1. No tax rate printed ("Tax 250.00" only): the single known VAT rate that reproduces the printed
   tax exactly (per-line method) is used, and goes on the ERP draft lines.
2. Item row with single spaces between columns (common after OCR): accepted only when
   quantity x unit price = amount exactly.

Both must stay safe: ambiguous or inconsistent documents remain unvalidated (review).
"""
from __future__ import annotations

import json
from decimal import Decimal as D
from email.mime.text import MIMEText

import pytest

from agent import llm, money, runner
from agent.config import load_settings
from agent.erp import ErpClient
from agent.facts import _items, fold
from agent.models import ExtractedDoc, Line
from agent.validate import validate


def _doc(rows, untaxed, tax, total, doc_type="invoice"):
    lines = [Line(description="Item", qty=D(q), unit_price=D(p), line_total=money.line_amount(D(q), D(p)))
             for q, p in rows]
    return ExtractedDoc(doc_type=doc_type, lines=lines, untaxed=D(untaxed), tax=D(tax), total=D(total))


# --- Rule 1: rate inference -------------------------------------------------------------------------

@pytest.mark.parametrize("rows,untaxed,tax,total,rate", [
    ([("10", "125")], "1250", "250", "1500", "20"),
    ([("10", "1250")], "12500", "2250", "14750", "18"),
    ([("3", "19.99"), ("2", "5.25")], "70.47", "3.88", "74.35", "5.5"),
    ([("7", "48.5"), ("7", "185")], "1634.50", "326.90", "1961.40", "20"),
    ([("4", "12.5")], "50.00", "5.00", "55.00", "10"),
    ([("100", "10")], "1000", "21", "1021", "2.1"),
])
def test_rate_inferred_when_exactly_one_known_rate_fits(rows, untaxed, tax, total, rate):
    assert money.infer_rate(_doc(rows, untaxed, tax, total)) == D(rate)


def test_rate_not_inferred_when_ambiguous():
    # 0.10 at 20 % or 21 % or 19 %... all round to 0.02: several rates fit, so none is chosen.
    assert money.infer_rate(_doc([("1", "0.10")], "0.10", "0.02", "0.12")) is None


@pytest.mark.parametrize("tax,total", [("251.00", "1501.00"), ("333.33", "1583.33")])
def test_rate_not_inferred_when_no_known_rate_fits(tax, total):
    assert money.infer_rate(_doc([("10", "125")], "1250", tax, total)) is None


def test_rate_not_inferred_when_a_rate_is_printed_or_totals_disagree():
    d = _doc([("10", "125")], "1250", "250", "1500")
    d.tax_rate = D("10")
    assert money.infer_rate(d) is None  # the printed rate wins; totals_ok then reports the mismatch
    assert money.infer_rate(_doc([("10", "125")], "1250", "250", "1600")) is None  # total wrong


def test_validation_sets_inferred_rate_and_notes_it():
    d = _doc([("10", "125")], "1250", "250", "1500")
    d.invoice_number, d.invoice_date, d.currency = "AF-1", "2026-06-12", "EUR"
    ok, problems = validate(d, "AF-1 10 125 1250 1250 250 1500", ocr=False)
    assert ok, problems
    assert d.tax_rate == D("20") and any("inferred" in n for n in d.notes)


def test_credit_note_rate_inferred():
    assert money.infer_rate(_doc([("10", "20")], "200", "40", "240", "credit_note")) == D("20")


# --- Rule 2: single-space item rows -------------------------------------------------------------------

def _rows(lines):
    items, _used = _items(lines, [fold(l) for l in lines], "en")
    return [(i.description, i.qty, i.unit_price, i.line_total) for i in items]


def test_single_space_row_parsed_when_arithmetic_holds():
    assert _rows(["Description Qty Unit price Amount", "Kitchen / office supplies 10 125.00 1250.00"]) == \
           [("Kitchen / office supplies", D("10"), D("125.00"), D("1250.00"))]


@pytest.mark.parametrize("line", [
    "Lyon 69003 12 15",            # address with numbers
    "Order 3 of 5 15",             # words between the numbers
    "Widget 2 10.00 25.00",        # 2 x 10.00 is not 25.00
    "Invoice date 2026 06 12",     # date pieces
    "Subtotal 1250.00 EUR",        # a totals line
    "Tax 250.00 EUR",
    "TOTAL DUE 1500.00 EUR",
])
def test_single_space_decoys_are_not_items(line):
    assert _rows([line]) == []


def test_french_decimals_single_space_row():
    assert _rows(["Steel sheet 2mm 7 48,50 339,50"]) == [("Steel sheet 2mm", D("7"), D("48.50"), D("339.50"))]


# --- End to end: such an invoice from a known vendor with a matching PO is drafted --------------------

@pytest.fixture(autouse=True)
def no_models(monkeypatch):
    monkeypatch.setattr(llm, "cloud_available", lambda tier="fast": False)
    monkeypatch.setattr(llm, "local_available", lambda: False)


INVOICE = """Hello,

Please find our invoice {num} for your purchase order PN01009.

Kind regards,
Oliver Garnier
Aciers Durand SA

Aciers Durand SA
Lyon (FR36345678908)
SUPPLIER INVOICE
Invoice number: {num}
Invoice date: 2026-12-19
Currency: EUR
Purchase order: PN01009
Bill to: Atelier Nord SAS
IBAN: FR1720357993588116184514511
Description Qty Unit price Amount
Steel sheet 2mm 7 48.50 339.50
Pallet transport 7 185.00 1295.00
Subtotal 1634.50 EUR
Tax {tax} EUR
TOTAL DUE {total} EUR
"""


def _run(tmp_path, erp, body, eid):
    msg = MIMEText(body, "plain", "utf-8")
    msg["From"] = "Oliver Garnier <oliver.garnier@aciers.example>"
    msg["To"], msg["Subject"] = "factures@atelier-nord.example", "Invoice"
    msg["Date"] = "Sat, 19 Dec 2026 17:42:00 +0000"
    inbox = tmp_path / eid
    (inbox / "nord").mkdir(parents=True)
    (inbox / "nord" / f"{eid}.eml").write_bytes(msg.as_bytes())
    out = tmp_path / f"{eid}.jsonl"
    before = len(erp.actions())
    runner.run(load_settings({"INBOX_DIR": str(inbox), "OUTPUT_FILE": str(out)}), ErpClient(erp.url, erp.token))
    return json.loads(out.read_text().splitlines()[0]), erp.actions()[before:]


def test_no_rate_single_space_invoice_is_drafted_with_inferred_rate(tmp_path, mock_erp_shared):
    line, actions = _run(tmp_path, mock_erp_shared, INVOICE.format(num="GAP-001", tax="326.90", total="1961.40"),
                         "GAP001")
    assert line["decision"] == "draft", line["reason"]
    assert (line["untaxed"], line["tax"], line["total"]) == ("1634.50", "326.90", "1961.40")
    assert [a["action"] for a in actions] == ["create_draft"]
    assert [l["tax_rate"] for l in actions[0]["payload"]["lines"]] == [20.0, 20.0]


def test_no_rate_and_tax_no_known_rate_explains_goes_to_review(tmp_path, mock_erp_shared):
    line, actions = _run(tmp_path, mock_erp_shared, INVOICE.format(num="GAP-002", tax="300.00", total="1934.50"),
                         "GAP002")
    assert line["decision"] == "review", line
    assert actions == []
