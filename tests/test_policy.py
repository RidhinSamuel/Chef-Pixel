from decimal import Decimal as D

from agent.models import Line, SecuritySignals
from agent.policy import decide, match_po_lines
from agent.vendors import Resolution
from tests._p3 import FakeErp, invoice, vendor
from agent.models import Email

EM = Email(id="T1", client="nord", path="")
V1 = vendor("nord", 1)


def d(ex, sig=None, v=V1, erp=None, seen=None, res=None, client="nord"):
    return decide(client, EM, ex, sig or SecuritySignals(), v, erp or FakeErp(), seen if seen is not None else set(), res)


def test_draft_when_everything_matches():
    out = d(invoice())
    assert out.decision == "draft" and out.move_type == "in_invoice"
    assert out.po_products == ["Steel sheet 2mm", "Pallet transport"]


def test_rule_order_other_first_then_suspicious_then_duplicate():
    sus = SecuritySignals(suspicious=True, reasons=["Asks to change bank details."])
    assert d(invoice(doc_type="other")).reason == "Not a bill or credit note."
    assert d(invoice(doc_type="other"), sus).decision == "reject"
    out = d(invoice(invoice_number="F2026-1025"), sus)
    assert out.decision == "reject" and "bank" in out.reason
    assert d(invoice(invoice_number="f2026 1025")).reason.startswith("Same vendor and invoice number")
    assert d(invoice(), seen={(1, "F1")}).decision == "reject"


def test_duplicate_only_for_this_vendor_and_company():
    assert d(invoice(invoice_number="F2026-1579")).decision == "draft"  # a sud bill, not nord


def test_unknown_and_weak_vendor_review():
    assert d(invoice(), v=None).reason == "Unknown vendor for this company."
    assert d(invoice(), res=Resolution(V1, "fuzzy")).decision == "review"
    assert d(invoice(), res=Resolution(V1, "vat", conflict=True)).decision == "review"
    assert d(invoice(), client="est").decision == "review"


def test_credit_note_draft_without_po():
    out = d(invoice(doc_type="credit_note", po=None))
    assert out.decision == "draft" and out.move_type == "in_refund"


def test_invoice_po_rules():
    assert d(invoice(po=None)).reason == "No purchase order."
    assert "another vendor" in d(invoice(po="PN01004")).reason
    assert "not found" in d(invoice(po="PN09999")).reason
    erp = FakeErp()
    erp.data["nord"]["purchase_orders"][8]["state"] = "draft"
    assert "not confirmed" in d(invoice(), erp=erp).reason
    bad = invoice(lines=[Line("Steel sheet 2mm", D("7"), D("48.6"), None, None)])
    assert d(bad).reason == "Invoice lines do not match the purchase order."


def test_partial_invoice_and_ocr_description():
    po = [{"product": "Bottle 33cl (pallet)", "qty": 25, "price": 412.0}, {"product": "X", "qty": 1, "price": 1}]
    assert match_po_lines([Line("Bottle 33c! (pallet)", D("25"), D("412.0"))], po, ocr=True)[0] == ["Bottle 33cl (pallet)"]
    assert match_po_lines([Line("Bottle 33c! (pallet)", D("25"), D("412.0"))], po, ocr=False)[0] is None
    two = [Line("X", D("1"), D("1")), Line("X", D("1"), D("1"))]
    assert match_po_lines(two, po)[0] is None  # each PO line used once


def test_extra_safety_never_drafts():
    assert d(invoice(validated=False)).decision == "review"
    assert d(invoice(confidence=0.5)).decision == "review"
    assert d(invoice(currency="USD")).decision == "review"
    assert d(invoice(multiple_invoices=True)).decision == "review"
    assert d(invoice(), SecuritySignals(review_reasons=["IBAN not checked"])).decision == "review"
    assert d(invoice(total=D("1961.41"))).decision == "review"
    assert d(invoice(doc_type="credit_note", validated=False)).decision == "review"


def test_erp_errors_give_review_not_draft():
    assert d(invoice(), erp=FakeErp(fail={"bills"})).decision == "review"
    assert d(invoice(), erp=FakeErp(fail={"purchase_orders"})).decision == "review"
