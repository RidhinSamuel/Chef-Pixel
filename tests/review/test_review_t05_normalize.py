"""Review of T05: amounts, dates, money math, ReDoS."""
from __future__ import annotations

import re
from datetime import date
from decimal import Decimal as D

import pytest

from _util import timed
from agent import money, normalize
from agent.models import ExtractedDoc, Line
from agent.normalize import date_is_ambiguous, detect_currency, fmt_amount, parse_amount, parse_date, parse_price

AMOUNTS = [
    ("1 234,50", None, "1234.50"), ("1.234,50", None, "1234.50"), ("1,234.50", None, "1234.50"),
    ("1234.50", None, "1234.50"), ("1 295,00 EUR", None, "1295.00"), ("EUR 1,212.50", None, "1212.50"),
    ("$1,145.00", None, "1145.00"), ("-185,00", None, "-185.00"), ("(185.00)", None, "-185.00"),
    ("185,00-", None, "-185.00"), ("\u2212185,00", None, "-185.00"), ("1\u00a0234,50", None, "1234.50"),
    ("1\u202f234,50", None, "1234.50"), ("1\u2009234,50", None, "1234.50"), ("1.234.567,89", None, "1234567.89"),
    ("1,234,567.89", None, "1234567.89"), ("1'234.50", None, "1234.50"), ("1\u2019234.50", None, "1234.50"),
    ("1,234", None, "1234"), ("1.234", None, "1234"), ("1,234", "fr", "1.234"), ("1.234", "en", "1.234"),
    ("0,785", None, "0.785"), ("12,5", None, "12.5"), ("1 234,50 €", None, "1234.50"), ("€1.234,50", None, "1234.50"),
    ("EUR -1 234,50", None, "-1234.50"), ("1 234 567", None, "1234567"), ("1,234.5678", None, "1234.5678"),
]


@pytest.mark.parametrize("s,hint,want", AMOUNTS)
def test_parse_amount(s, hint, want):
    assert parse_amount(s, hint) == D(want)


@pytest.mark.parametrize("s", ["", "abc", "1.234,", "1,23,456", "1 234.567,89", "--5", "+-5", "1e5", "NaN",
                               "Infinity", "0x10", "1" * 70, "12 .5", "1_000", None, True, object()])
def test_parse_amount_rejects(s):
    assert parse_amount(s) is None


@pytest.mark.parametrize("s,want", [("EUR1,212.50", "1212.50"), ("USD1,145.00", "1145.00"), ("1212.50EUR", "1212.50"),
                                    ("1 212,50EUR", "1212.50")])
def test_amount_currency_glued_to_number(s, want):
    """BUG: the ISO-code regex needs a word boundary, so a code glued to the digits ('EUR1,212.50',
    listed in the review brief and common in PDF text layers) returns None."""
    assert parse_amount(s) == D(want)


@pytest.mark.parametrize("s,hint,want", [("4.785", None, "4.785"), ("4,785", "fr", "4.785"), ("17,835", "fr", "17.835"),
                                         ("0,785", None, "0.785"), ("1 234,567", None, "1234.567")])
def test_parse_price_keeps_decimals(s, hint, want):
    assert parse_price(s, hint) == D(want)


def test_parse_price_no_hint_comma_three_digits_is_ambiguous():
    """Orchestrator decision (round 2): with no hint, a lone comma followed by exactly 3 digits
    ('17,835') is ambiguous and returns None; with hint 'fr' the comma is the decimal separator."""
    assert parse_price("17,835") is None
    assert parse_price("17,835", "fr") == D("17.835")
    assert parse_price("4,785", "fr") == D("4.785")


DATES = [
    ("21/12/2026", None, date(2026, 12, 21)), ("12/21/2026", "US", date(2026, 12, 21)),
    ("03/04/2026", None, date(2026, 4, 3)), ("03/04/2026", "US", date(2026, 3, 4)),
    ("18/12/2026", "US", date(2026, 12, 18)), ("2026-12-01", None, date(2026, 12, 1)),
    ("01.02.2026", None, date(2026, 2, 1)), ("3/4/26", None, date(2026, 4, 3)),
    ("1er mars 2026", None, date(2026, 3, 1)), ("le 1er janvier 2026", None, date(2026, 1, 1)),
    ("21 décembre 2026", None, date(2026, 12, 21)), ("21 decembre 2026", None, date(2026, 12, 21)),
    ("15 août 2026", None, date(2026, 8, 15)), ("15 aout 2026", None, date(2026, 8, 15)),
    ("1 fév. 2026", None, date(2026, 2, 1)), ("20 Dec 2026", None, date(2026, 12, 20)),
    ("Dec 20, 2026", None, date(2026, 12, 20)), ("December 20th, 2026", None, date(2026, 12, 20)),
    ("20-Dec-2026", None, date(2026, 12, 20)),
]


@pytest.mark.parametrize("s,country,want", DATES)
def test_parse_date(s, country, want):
    assert parse_date(s, country) == want


@pytest.mark.parametrize("s", ["31/02/2026", "30/02/26", "2026-13-01", "29/02/2027", "00/01/2026", "32 mars 2026",
                               "march 2026", "", None, 20261201])
def test_parse_date_impossible(s):
    assert parse_date(s) is None


def test_date_ambiguity_flag():
    assert date_is_ambiguous("03/04/2026") and not date_is_ambiguous("13/04/2026") and not date_is_ambiguous("04/04/2026")


def test_two_digit_year_with_month_name():
    """GAP (minor): '2 mars 26' / '20 Dec 26' are not parsed (numeric 2-digit years are)."""
    assert parse_date("2 mars 26") == date(2026, 3, 2)


def test_detect_currency():
    assert detect_currency("Total 1 234,50 €") == "EUR"
    assert detect_currency("Amount due: US$ 1,145.00") == "USD"
    assert detect_currency("Prix 100 euros") == "EUR"
    assert detect_currency("nothing here") is None


# --- money ----------------------------------------------------------------------------------------

@pytest.mark.parametrize("x,want", [("0.005", "0.01"), ("2.675", "2.68"), ("-0.005", "-0.01"), ("1.004999", "1.00"),
                                    ("0.0049999999999", "0.00"), ("2.665", "2.67"), ("1E+3", "1000.00")])
def test_round2_half_up(x, want):
    assert money.round2(D(x)) == D(want)


def test_line_math_exact():
    assert money.line_amount(D("3"), D("0.1")) == D("0.30")
    assert money.line_amount(D("15"), D("6.175")) == D("92.63")  # 92.625 -> 92.63
    assert money.line_tax(D("10.05"), D("5.5")) == D("0.55")  # 0.55275
    assert money.line_tax(D("0.025"), D("20")) == D("0.01")  # 0.005 -> 0.01


def test_compute_totals_per_line_beats_global():
    lines = [Line("a", D("1"), D("0.025"), D("20")), Line("b", D("1"), D("0.025"), D("20"))]
    # per line: amounts 0.03 + 0.03 (0.025 -> 0.03); tax 0.01 + 0.01
    assert money.compute_totals(lines) == (D("0.06"), D("0.02"), D("0.08"))


def test_totals_ok_mixed_rates_and_credit_note():
    doc = ExtractedDoc(doc_type="invoice", lines=[Line("a", D("2"), D("10.005"), D("20")), Line("b", D("1"), D("5"), D("5.5"))],
                       untaxed=D("25.01"), tax=D("4.28"), total=D("29.29"))
    assert money.totals_ok(doc)[0], money.totals_ok(doc)
    doc.doc_type = "credit_note"
    doc.untaxed, doc.tax, doc.total = -doc.untaxed, -doc.tax, -doc.total
    assert money.totals_ok(doc)[0]
    doc.doc_type = "invoice"
    assert not money.totals_ok(doc)[0]


def test_totals_ok_off_by_a_cent_rejected():
    doc = ExtractedDoc(doc_type="invoice", lines=[Line("a", D("3"), D("33.33"), D("20"))],
                       untaxed=D("99.99"), tax=D("20.00"), total=D("120.00"))
    assert not money.totals_ok(doc)[0]


def test_totals_ok_never_raises_on_bad_lines():
    for lines in ([Line("a", None, D("1"))], [Line("a", D("1"), D("NaN"), D("20"))], [Line("a", D("1E+40"), D("1E+40"), D("20"))]):
        ok, why = money.totals_ok(ExtractedDoc(lines=lines, total=D("1"), tax_rate=D("20")))
        assert ok is False and why


def test_money_rejects_float_inputs():
    """DEVIATION (minor): money accepts floats (converted via repr), which hides float contamination
    (0.1 + 0.2 silently becomes 0.30). ARCHITECTURE 10 says Decimal everywhere, never float."""
    with pytest.raises(TypeError):
        money.round2(0.1 + 0.2)


def test_compute_totals_huge_raises_valueerror_only():
    """Docstring promises ValueError; a huge value raises decimal.InvalidOperation instead."""
    with pytest.raises(ValueError):
        money.compute_totals([Line("a", D("1E+30"), D("1"), D("20"))])


# --- ReDoS: every regex of normalize, ingest, erp against 50k adversarial strings ---------------------

ADVERSARIAL = ["1" * 50_000, "1." * 25_000, "1," * 25_000, "1 " * 25_000, "a" * 50_000, "12/" * 16_000,
               "1 decembre " * 5_000, "$" * 50_000, "(" * 25_000 + ")" * 25_000, "rgb(" + "1," * 25_000,
               "hsl(" + "1 " * 25_000, "/*" * 25_000, "content:'" * 5_000, "#" + "f" * 50_000, "\u00a0" * 50_000,
               "1er" * 16_000, "jan " * 12_000 + "2026"]


@pytest.mark.parametrize("fn", [normalize.parse_amount, normalize.parse_price, normalize.parse_date,
                                normalize.date_is_ambiguous, normalize.detect_currency, normalize.fmt_amount,
                                normalize.fmt_date])
def test_normalize_functions_linear(fn):
    for s in ADVERSARIAL:
        _, dt = timed(fn, s)
        assert dt < 0.5, (fn.__name__, s[:20], dt)


def test_all_module_regexes_fast():
    from agent import erp, ingest
    slow = []
    for mod in (normalize, ingest, erp):
        for name in dir(mod):
            pat = getattr(mod, name)
            if isinstance(pat, re.Pattern):
                for s in ADVERSARIAL:
                    s = s[:20_000]
                    _, dt = timed(lambda: list(pat.finditer(s)))
                    if dt > 0.25:
                        slow.append((mod.__name__, name, s[:10], round(dt, 2)))
    assert slow == []


def test_totals_ok_rate_inference_too_permissive():
    """RISK (minor): with no rate extracted, any of 22 EU rates that reproduces the printed tax is accepted.
    A French invoice whose tax was printed at 19% (wrong for FR) passes as 'arithmetically correct'.
    Inference should be limited to the vendor country's rates or end in review."""
    doc = ExtractedDoc(doc_type="invoice", lines=[Line("a", D("3"), D("33.33"))],
                       untaxed=D("99.99"), tax=D("19.00"), total=D("118.99"))
    assert money.totals_ok(doc)[0] is False
