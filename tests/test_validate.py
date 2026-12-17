from decimal import Decimal as D

from agent.validate import validate
from tests._p3 import invoice

RAW = ("FACTURE F1 du 1 decembre 2026\nCommande PN01009\nSteel sheet 2mm ; 7 ; 48.5 ; 339,50 EUR\n"
       "Pallet transport ; 7 ; 185.0 ; 1 295,00 EUR\nTotal HT 1 634,50\nTVA 20% 326,90\nTotal TTC 1 961,40 EUR")


def test_valid_invoice_passes():
    ok, problems = validate(invoice(), RAW)
    assert ok, problems


def test_hallucinated_values_fail():
    assert not validate(invoice(invoice_number="F2"), RAW)[0]
    assert not validate(invoice(po="PN01010"), RAW)[0]
    assert not validate(invoice(total=D("1961.41")), RAW)[0]


def test_totals_and_dates_and_currency():
    assert not validate(invoice(tax=D("326.91")), RAW.replace("326,90", "326,91"))[0]
    assert not validate(invoice(due_date="2026-11-01"), RAW)[0]
    assert not validate(invoice(currency="euro"), RAW)[0]
    assert not validate(invoice(invoice_date=None), RAW)[0]


def test_reference_spacing_and_ocr_folding():
    assert validate(invoice(invoice_number="F 1"), RAW)[0]
    ocr_raw = RAW.replace("PN01009", "PNO1OO9")
    assert not validate(invoice(), ocr_raw, ocr=False)[0]
    assert validate(invoice(), ocr_raw, ocr=True)[0]


def test_other_needs_nothing():
    assert validate(invoice(doc_type="other", invoice_number=None, lines=[]), "")[0]
