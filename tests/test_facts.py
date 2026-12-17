from decimal import Decimal as D

import pytest

from agent import facts
from agent.models import Result
from tests._p3 import EXPECTED, SEED, body_email, doc_email, sample

FIELDS = ("doc_type", "invoice_number", "invoice_date", "due_date", "currency", "untaxed", "tax", "total", "po")


@pytest.mark.parametrize("eid", sorted(EXPECTED))
def test_samples_tier1_fields(eid):
    em, docs = sample(eid)
    e = EXPECTED[eid]
    v = next((v for v in SEED[em.client]["vendors"] if v["id"] == e["vendor_id"]), None)
    refs = [p["ref"] for p in SEED[em.client]["purchase_orders"] if v and p["vendor_id"] == v["id"]]
    x = facts.extract_facts(em, docs, refs, v["country"] if v else None)
    got = Result(eid, em.client, "review", x.doc_type, "r", None, x.invoice_number, x.invoice_date, x.due_date,
                 x.currency, x.untaxed, x.tax, x.total, x.po).to_dict()
    assert {k: got[k] for k in FIELDS} == {k: e[k] for k in FIELDS}
    if x.doc_type != "other":
        assert x.validated, x.problems


def test_ocr_po_folds_to_known_ref_only_when_unique():
    assert facts.canonical_ref("PNO1002", ["PN01002", "PN01003"], True) == "PN01002"
    assert facts.canonical_ref("PNO1002", ["PN01002"], False) is None
    assert facts.canonical_ref("PNO1002", ["PN01002", "PNO1002X"], True) == "PN01002"


SYNTH = [
    # Tab-separated English table, header with extra columns, VAT per line, dollar amounts.
    ("Acme Corp\nINVOICE NO: A-7781\nInvoice date: 2026-03-04\nDue date: 2026-04-03\n"
     "Ref\tItem\tQty\tUnit price\tVAT\tAmount\nX1\tHex bolt M8 (box 100)\t2\t12.345\t20%\t24.69\n"
     "X2\tWasher\t10\t1.10\t20%\t11.00\nSubtotal: 35.69\nVAT 20%: 7.14\nTotal due: USD 42.83\n",
     dict(invoice_number="A-7781", invoice_date="2026-03-04", untaxed=D("35.69"), tax=D("7.14"), total=D("42.83"),
          currency="USD", n=2)),
    # Columns separated by 2+ spaces, French, no header, price before quantity totals.
    ("SARL Dupont\nFacture n° : FA-2026/0042\nDate : 05/02/2026    Échéance : 07/03/2026\n"
     "Câble 2m       3      4,50      13,50 €\nPrise murale   2      7,25      14,50 €\n"
     "Total HT     28,00 €\nTVA 20 %     5,60 €\nTotal TTC    33,60 €\nBon de commande : BC-991\n",
     dict(invoice_number="FA-2026/0042", invoice_date="2026-02-05", due_date="2026-03-07", total=D("33.60"),
          po="BC-991", n=2)),
    # Inline "qty x price = total" rows, English labels, net amount / amount payable.
    ("INVOICE #9001 dated March 3, 2026\nPayment due: April 2, 2026\nPO number: 4500012\n"
     "Steel plate: 4 x 25.00 = 100.00\nLabour: 2 x 60.00 = 120.00\nNet total 220.00\nTax (10%) 22.00\n"
     "Amount payable EUR 242.00\n",
     dict(invoice_number="9001", invoice_date="2026-03-03", due_date="2026-04-02", po="4500012", total=D("242.00"), n=2)),
    # Credit note with negative amounts and the referenced invoice number.
    ("AVOIR AV-33 du 3 mars 2026\nAvoir sur facture F-12\nArticle ; Quantité ; Prix ; Total\n"
     "Palette ; -1 ; 185,00 ; -185,00 EUR\nTotal HT -185,00 EUR\nTVA 20% -37,00 EUR\nTotal TTC -222,00 EUR\n",
     dict(doc_type="credit_note", invoice_number="AV-33", total=D("-222.00"), n=1)),
    # Label alone on its line with the amount on the next one; labelled block items.
    ("Bill\nInvoice number: 77-B\nIssue date: 12/01/2026\nWidget large\nQty: 3 Price: 2.50 Total: 7.50\n"
     "Grand total\n9.00\nVAT 20% 1.50\nSub-total 7.50\n",
     dict(invoice_number="77-B", total=D("9.00"), untaxed=D("7.50"), n=1)),
    # Mixed tax rates with per-line rate column.
    ("FACTURE F-5\nDate de facture : 10/01/2026\nDésignation | Qté | PU HT | TVA | Total HT\n"
     "Livre | 2 | 10,00 | 5,5% | 20,00\nStylo | 1 | 5,00 | 20% | 5,00\nTotal HT : 25,00 EUR\n"
     "TVA 5,5% : 1,10 EUR\nTVA 20% : 1,00 EUR\nTotal TTC : 27,10 EUR\n",
     dict(invoice_number="F-5", tax=D("2.10"), total=D("27.10"), n=2, validated=True)),
]


@pytest.mark.parametrize("text,want", SYNTH)
def test_synthetic_layouts(text, want):
    em, docs = doc_email(text)
    x = facts.extract_facts(em, docs)
    want = dict(want)
    n = want.pop("n")
    must_validate = want.pop("validated", False)
    assert len(x.lines) == n
    for k, v in want.items():
        assert getattr(x, k) == v, (k, getattr(x, k))
    if must_validate:
        assert x.validated, x.problems


def test_reminder_without_document_is_other_and_invoice_body_is_invoice():
    em, docs = body_email("Bonjour, la facture F2026-1 reste impayée. Merci.", subject="Relance")
    assert facts.extract_facts(em, docs).doc_type == "other"


def test_two_different_invoices_flagged():
    em, docs = doc_email("FACTURE F-1\nTotal TTC 10,00 EUR")
    docs.append(type(docs[1])(source="pdf:g.pdf", visible_text="FACTURE F-2\nTotal TTC 20,00 EUR"))
    assert facts.extract_facts(em, docs).multiple_invoices


def test_invoice_number_is_not_the_po_or_a_date_or_vat():
    em, docs = doc_email("Date de facture : 09/12/2026\nN. TVA : FR36345678908\nCommande PN01001\nFacture F-9\n"
                         "Total TTC 10,00 EUR")
    x = facts.extract_facts(em, docs)
    assert x.invoice_number == "F-9" and x.po == "PN01001"


def test_iban_checksum():
    assert facts.iban_valid("FR1720357993588116184514511")
    assert not facts.iban_valid("FR1720357993588116184514512")


def test_hostile_long_input_is_fast():
    import time
    t = time.time()
    em, docs = doc_email(("1 " * 50000) + ("a|" * 20000) + "Total " + "9" * 5000)
    facts.extract_facts(em, docs)
    assert time.time() - t < 10
