from decimal import Decimal as D
from pathlib import Path

from agent.actions import create_if_draft
from agent.models import Decision, Line
from tests._p3 import FakeErp, invoice, vendor

V1 = vendor("nord", 1)
DRAFT = Decision("draft", "ok", move_type="in_invoice", po_products=["Steel sheet 2mm", "Pallet transport"])


def test_nothing_unless_draft():
    erp = FakeErp()
    for dec in ("review", "reject"):
        assert create_if_draft("nord", "P1", Decision(dec, "x"), invoice(), V1, erp) is None
    assert erp.created == []


def test_payload():
    erp = FakeErp()
    bid = create_if_draft("nord", "P1", DRAFT, invoice(), V1, erp)
    assert bid == 7001
    _c, p = erp.created[0]
    assert p["source_email"] == "P1" and p["vendor_id"] == 1 and p["move_type"] == "in_invoice"
    assert p["lines"][0] == {"description": "Steel sheet 2mm", "qty": D("7"), "unit_price": D("48.5"), "tax_rate": D("20")}


def test_credit_note_positive_and_po_name_or_printed_description():
    erp = FakeErp()
    cn = invoice(doc_type="credit_note", po=None, lines=[Line("Pallet transport", D("-1"), D("-185.0"))],
                 untaxed=D("-185"), tax=D("-37"), total=D("-222"))
    create_if_draft("nord", "P4", Decision("draft", "ok", move_type="in_refund"), cn, V1, erp)
    line = erp.created[0][1]["lines"][0]
    assert line["qty"] == 1 and line["unit_price"] == D("185.0") and erp.created[0][1]["move_type"] == "in_refund"


def test_failures_return_none():
    assert create_if_draft("nord", "P1", DRAFT, invoice(), V1, FakeErp(fail={"create_draft"})) is None
    assert create_if_draft("nord", "P1", DRAFT, invoice(invoice_number=None), V1, FakeErp()) is None
    no_rate = invoice(tax_rate=None, tax=D("326.90"))
    assert create_if_draft("nord", "P1", DRAFT, no_rate, V1, FakeErp()) is None


def test_only_actions_calls_create_draft():
    root = Path(__file__).resolve().parent.parent / "agent"
    callers = [p.name for p in root.glob("*.py") if ".create_draft(" in p.read_text() and p.name != "erp.py"]
    assert callers == ["actions.py"]
