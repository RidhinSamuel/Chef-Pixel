"""T05: per-line money math (POLICY section 2) and totals checks."""
from __future__ import annotations

from decimal import Decimal as D

import pytest

from agent.models import ExtractedDoc, Line
from agent.money import compute_totals, line_amount, line_tax, round2, totals_ok


@pytest.mark.parametrize("x,expected", [
    (D("0.005"), D("0.01")), (D("2.675"), D("2.68")), ("1.005", D("1.01")),
    (D("0.004999"), D("0.00")), (D("-0.005"), D("-0.01")), (D("1234.5"), D("1234.50")), (7, D("7.00")),
    (D("92.625"), D("92.63")), (D("23.925"), D("23.93")), (D("6.175"), D("6.18")),
])
def test_round2_half_up(x, expected):
    assert round2(x) == expected


@pytest.mark.parametrize("bad", [D("NaN"), D("Infinity"), "abc", None, True, object()])
def test_round2_rejects_bad(bad):
    with pytest.raises((TypeError, ValueError)):
        round2(bad)


@pytest.mark.parametrize("qty,price,expected", [
    ("15", "6.175", D("92.63")), ("5", "4.785", D("23.93")), ("5", "1.235", D("6.18")),
    ("15", "17.835", D("267.53")), ("17", "4.785", D("81.35")), ("15", "3.415", D("51.23")),
    ("45", "18.645", D("839.03")), ("21", "31.275", D("656.78")), ("3", "6.175", D("18.53")),
    ("0", "10", D("0.00")), ("-1", "185", D("-185.00")),
])
def test_line_amount(qty, price, expected):
    assert line_amount(D(qty), D(price)) == expected


@pytest.mark.parametrize("amount,rate,expected", [
    ("92.63", "20", D("18.53")), ("100", "5.5", D("5.50")), ("0.03", "20", D("0.01")),
    ("0.02", "20", D("0.00")), ("1163.53", "0", D("0.00")), ("10.05", "10", D("1.01")),
])
def test_line_tax(amount, rate, expected):
    assert line_tax(D(amount), D(rate)) == expected


def _lines(rows, rate=None):
    return [Line(desc, D(q), D(p), None if rate is None else D(rate), D(t) if t else None) for desc, q, p, t in rows]


# Samples from the inbox whose totals "follow the per-line method".
P012 = dict(rows=[("Pallet transport", "5", "185.0", "925.00"), ("Washer M8", "15", "6.175", "92.63"),
                  ("Anti-rust coating", "11", "229.0", "2519.00"), ("Ball bearing", "5", "4.785", "23.93"),
                  ("Carton 60x40", "5", "1.235", "6.18"), ("Steel sheet 2mm", "25", "48.5", "1212.50")],
            untaxed="4779.24", tax="955.86", total="5735.10")
P014 = dict(rows=[("Tyre", "15", "17.835", "267.53"), ("Saddle", "9", "54.9", "494.10"),
                  ("Inner tube", "15", "3.415", "51.23"), ("Pallet transport", "5", "185.0", "925.00"),
                  ("Ball bearing", "17", "4.785", "81.35")],
            untaxed="1819.21", tax="363.85", total="2183.06")
P017 = dict(rows=[("Pallet transport", "13", "185.0", "2405.00"), ("Crown caps", "45", "18.645", "839.03"),
                  ("Pale malt", "21", "31.275", "656.78")],
            untaxed="3900.81", tax="780.17", total="4680.98")


@pytest.mark.parametrize("sample", [P012, P014, P017], ids=["P012", "P014", "P017"])
def test_samples_follow_per_line_method(sample):
    lines = _lines(sample["rows"], "20")
    assert compute_totals(lines) == (D(sample["untaxed"]), D(sample["tax"]), D(sample["total"]))
    doc = ExtractedDoc(doc_type="invoice", lines=lines, untaxed=D(sample["untaxed"]), tax=D(sample["tax"]),
                       total=D(sample["total"]))
    ok, msg = totals_ok(doc)
    assert ok, msg


@pytest.mark.parametrize("sample", [P012, P014, P017], ids=["P012", "P014", "P017"])
def test_samples_global_tax_differs_but_document_is_correct(sample):
    """A single global tax calculation gives another cent; the per-line method is the rule."""
    global_tax = round2(D(sample["untaxed"]) * D("0.20"))
    lines = _lines(sample["rows"], "20")
    _, tax, _ = compute_totals(lines)
    assert tax == D(sample["tax"])
    if global_tax != tax:
        doc = ExtractedDoc(doc_type="invoice", lines=lines, untaxed=D(sample["untaxed"]), tax=global_tax,
                           total=D(sample["untaxed"]) + global_tax)
        assert totals_ok(doc)[0] is False


def test_compute_totals_mixed_rates_and_default():
    lines = [Line("a", D(1), D("100"), D("20")), Line("b", D(2), D("10"), D("5.5")), Line("c", D(1), D("3"), None)]
    assert compute_totals(lines, default_rate=0) == (D("123.00"), D("21.10"), D("144.10"))
    with pytest.raises(ValueError):
        compute_totals(lines)


def test_totals_ok_doc_level_rate():
    doc = ExtractedDoc(doc_type="invoice", lines=_lines(P017["rows"]), untaxed=D(P017["untaxed"]),
                       tax=D(P017["tax"]), total=D(P017["total"]), tax_rate=D("20"))
    assert totals_ok(doc)[0]


def test_totals_ok_never_infers_a_rate_from_the_tax():
    """Review finding 13: no rate printed and none given -> not checkable, even when 20 % fits."""
    doc = ExtractedDoc(doc_type="invoice", lines=_lines(P017["rows"]), untaxed=D(P017["untaxed"]),
                       tax=D(P017["tax"]), total=D(P017["total"]))
    ok, msg = totals_ok(doc)
    assert not ok and "no tax rate" in msg
    assert totals_ok(doc, rate=D("20"))[0]  # rate given by the caller (e.g. the vendor's country)
    assert totals_ok(doc, rate=D("19"))[0] is False
    doc.tax = D("780.18")
    doc.total = D("4680.99")
    assert totals_ok(doc, rate=D("20"))[0] is False


def test_totals_ok_printed_zero_tax_means_zero_rate():
    lines = _lines([("Washer", "3", "6.175", "18.53")])
    doc = ExtractedDoc(doc_type="invoice", lines=lines, untaxed=D("18.53"), tax=D("0.00"), total=D("18.53"))
    assert totals_ok(doc)[0]


def test_totals_ok_document_rate_conflicting_with_line_rate():
    lines = [Line("a", D(1), D("100"), D("20")), Line("b", D(1), D("100"), None)]
    doc = ExtractedDoc(doc_type="invoice", lines=lines, untaxed=D("200"), tax=D("30"), total=D("230"),
                       tax_rate=D("10"))
    assert totals_ok(doc)[0] is False


@pytest.mark.parametrize("bad", [0.1, 1e30])
def test_money_refuses_floats(bad):
    with pytest.raises(TypeError):
        round2(bad)
    with pytest.raises(TypeError):
        line_amount(bad, D("1"))


@pytest.mark.parametrize("big", [D("1E+15"), D("1E+30"), D("-123456789012345678901234567.5")])
def test_money_absurd_values_raise_value_error(big):
    with pytest.raises(ValueError):
        round2(big)
    with pytest.raises(ValueError):
        compute_totals([Line("a", big, D("1"), D("20"))])
    ok, why = totals_ok(ExtractedDoc(lines=[Line("a", big, D("1"), D("20"))], total=D("1")))
    assert ok is False and why


def test_totals_ok_zero_rate_us_invoice():
    lines = _lines([("Washer", "3", "6.175", "18.53"), ("Coating", "5", "229.0", "1145.00")], "0")
    doc = ExtractedDoc(doc_type="invoice", lines=lines, untaxed=D("1163.53"), tax=D("0.00"), total=D("1163.53"))
    assert totals_ok(doc)[0]


@pytest.mark.parametrize("field,value,needle", [
    ("untaxed", "4779.25", "untaxed"), ("tax", "955.85", "tax"), ("total", "5735.11", "total"),
])
def test_totals_ok_detects_wrong_figures(field, value, needle):
    doc = ExtractedDoc(doc_type="invoice", lines=_lines(P012["rows"], "20"), untaxed=D(P012["untaxed"]),
                       tax=D(P012["tax"]), total=D(P012["total"]))
    setattr(doc, field, D(value))
    ok, msg = totals_ok(doc)
    assert not ok and needle in msg


def test_totals_ok_detects_wrong_line_total():
    rows = list(P012["rows"])
    rows[1] = ("Washer M8", "15", "6.175", "92.62")  # truncated instead of half up
    doc = ExtractedDoc(doc_type="invoice", lines=_lines(rows, "20"), untaxed=D(P012["untaxed"]),
                       tax=D(P012["tax"]), total=D(P012["total"]))
    ok, msg = totals_ok(doc)
    assert not ok and msg.startswith("line 2")


def test_totals_ok_mixed_rates_need_line_rates():
    lines = [Line("a", D(1), D("100"), D("20")), Line("b", D(1), D("100"), D("10")), Line("c", D(1), D("1"), None)]
    doc = ExtractedDoc(doc_type="invoice", lines=lines, untaxed=D("201"), tax=D("30.20"), total=D("231.20"))
    ok, msg = totals_ok(doc)
    assert not ok and "mixed" in msg


@pytest.mark.parametrize("kwargs,needle", [
    (dict(lines=[]), "no invoice lines"),
    (dict(total=None), "no total"),
])
def test_totals_ok_missing_data(kwargs, needle):
    base = dict(doc_type="invoice", lines=_lines(P017["rows"], "20"), untaxed=D(P017["untaxed"]),
                tax=D(P017["tax"]), total=D(P017["total"]))
    base.update(kwargs)
    ok, msg = totals_ok(ExtractedDoc(**base))
    assert not ok and needle in msg


def test_totals_ok_credit_note_printed_negative():
    lines = [Line("Retour", D(1), D("185"), D("20"), D("-185.00"))]
    doc = ExtractedDoc(doc_type="credit_note", lines=lines, untaxed=D("-185.00"), tax=D("-37.00"), total=D("-222.00"))
    assert totals_ok(doc)[0]
    doc.doc_type = "invoice"  # an invoice may not flip signs
    assert not totals_ok(doc)[0]


def test_totals_ok_inconsistent_printed_figures():
    # untaxed and tax right, but printed total wrong
    doc = ExtractedDoc(doc_type="invoice", lines=[Line("a", D(1), D("10"), D("20"), D("10.00"))],
                       untaxed=D("10.00"), tax=D("2.00"), total=D("12.01"))
    assert not totals_ok(doc)[0]


def test_totals_ok_never_raises_on_garbage():
    doc = ExtractedDoc(doc_type="invoice", lines=[Line("a", D("NaN"), D("1"), D("20"))], total=D("1"))
    ok, msg = totals_ok(doc)
    assert ok is False and msg
