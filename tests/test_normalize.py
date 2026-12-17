"""T05: amounts, quantities, currencies, dates."""
from __future__ import annotations

import time
from datetime import date
from decimal import Decimal as D

import pytest

from agent.normalize import (date_is_ambiguous, detect_currency, fmt_amount, fmt_date, parse_amount,
                             parse_date, parse_price, parse_quantity)

AMOUNTS = [
    ("1 234,50", None, D("1234.50")),
    ("1.234,50", None, D("1234.50")),
    ("1,234.50", None, D("1234.50")),
    ("1234.50", None, D("1234.50")),
    ("1234,50", None, D("1234.50")),
    ("1 295,00 EUR", None, D("1295.00")),
    ("EUR 1,212.50", None, D("1212.50")),
    ("$1,145.00", None, D("1145.00")),
    ("US$ 1,145.00", None, D("1145.00")),
    ("1.234,50 €", None, D("1234.50")),
    ("€1234.5", None, D("1234.5")),
    ("£ 12.00", None, D("12.00")),
    ("-185,00", None, D("-185.00")),
    ("(185.00)", None, D("-185.00")),
    ("185,00-", None, D("-185.00")),
    ("\u2212185,00 EUR", None, D("-185.00")),
    ("- 185,00 €", None, D("-185.00")),
    ("1\u00a0234,50", None, D("1234.50")),  # no-break space
    ("1\u202f234,50", None, D("1234.50")),  # narrow no-break space
    ("1\u2009234,50", None, D("1234.50")),  # thin space
    ("1'234.50", None, D("1234.50")),
    ("12 345 678,90", None, D("12345678.90")),
    ("1.234.567", None, D("1234567")),
    ("1,234,567.89", None, D("1234567.89")),
    ("0,00", None, D("0.00")),
    ("0", None, D("0")),
    ("+12.5", None, D("12.5")),
    ("925,00 EUR", None, D("925.00")),
    ("6,18 EUR", None, D("6.18")),
    # ambiguous: one separator followed by 3 digits
    ("1,234", None, D("1234")),
    ("1.234", None, D("1234")),
    ("1,234", "fr", D("1.234")),
    ("1.234", "fr", D("1234")),
    ("1,234", "en", D("1234")),
    ("1.234", "en", D("1.234")),
    ("0,785", None, D("0.785")),
    ("1234,567", None, D("1234.567")),
    # rejects
    ("", None, None),
    ("abc", None, None),
    ("12 34", None, None),
    ("1.2.3", None, None),
    ("1,23,456.00", None, None),
    ("1,234.567.89", None, None),
    ("12,", None, None),
    (",50", None, None),
    ("1e5", None, None),
    ("NaN", None, None),
    ("Infinity", None, None),
    ("1" * 30, None, None),
    ("9" * 70, None, None),
    (None, None, None),
]


@pytest.mark.parametrize("s,hint,expected", AMOUNTS)
def test_parse_amount(s, hint, expected):
    assert parse_amount(s, hint=hint) == expected


@pytest.mark.parametrize("value,expected", [(D("12.5"), D("12.5")), (3, D("3")), (2.675, D("2.675")),
                                            (True, None), (float("nan"), None), (D("Infinity"), None)])
def test_parse_amount_non_strings(value, expected):
    assert parse_amount(value) == expected


@pytest.mark.parametrize("s,hint,expected", [
    ("4.785", None, D("4.785")),
    ("6.175", None, D("6.175")),
    ("185.0", None, D("185.0")),
    ("17,835", None, None),  # ambiguous without a hint (review: French decimal comma)
    ("17,835", "fr", D("17.835")),
    ("1,235", "en", D("1235")),
    ("0.5", None, D("0.5")),
    ("48,5", None, D("48.5")),
    ("$4.785", None, D("4.785")),
    ("1 234,5678", None, D("1234.5678")),
])
def test_parse_price(s, hint, expected):
    assert parse_price(s, hint=hint) == expected


@pytest.mark.parametrize("s,expected", [("5", D("5")), ("2,5", D("2.5")), ("1.000", D("1.000")), ("x", None), ("12.25", D("12.25"))])
def test_parse_quantity(s, expected):
    assert parse_quantity(s) == expected


@pytest.mark.parametrize("text,expected", [
    ("Total TTC 1 961,40 EUR", "EUR"),
    ("Montant : 925,00 €", "EUR"),
    ("Amount due: $1,163.53", "USD"),
    ("Total US$ 10", "USD"),
    ("Price in USD", "USD"),
    ("£12.00", "GBP"),
    ("total CHF 100", "CHF"),
    ("200 euros", "EUR"),
    ("no currency here: TVA SAS VAT", None),
    ("lowercase usd is not a code", None),
    ("$1 and $2 and EUR 3", "USD"),
    ("EUR 1 and $2", "EUR"),  # tie: first wins
    ("", None),
    (None, None),
])
def test_detect_currency(text, expected):
    assert detect_currency(text) == expected


DATES = [
    ("09/12/2026", None, date(2026, 12, 9)),
    ("09.12.2026", None, date(2026, 12, 9)),
    ("09-12-2026", None, date(2026, 12, 9)),
    ("2026-12-09", None, date(2026, 12, 9)),
    ("2026/12/09", None, date(2026, 12, 9)),
    ("12/18/2026", "US", date(2026, 12, 18)),
    ("01/17/2027", "US", date(2027, 1, 17)),
    ("03/04/2026", "US", date(2026, 3, 4)),
    ("03/04/2026", "FR", date(2026, 4, 3)),
    ("03/04/2026", None, date(2026, 4, 3)),
    ("18/12/2026", "US", date(2026, 12, 18)),  # impossible as month/day: only one reading
    ("12/18/2026", None, date(2026, 12, 18)),  # same, the other way round
    ("09/12/26", None, date(2026, 12, 9)),
    ("21 decembre 2026", None, date(2026, 12, 21)),
    ("21 décembre 2026", None, date(2026, 12, 21)),
    ("du 5 decembre 2026", None, date(2026, 12, 5)),
    ("1er février 2027", None, date(2027, 2, 1)),
    ("1er fevrier 2027", None, date(2027, 2, 1)),
    ("15 août 2026", None, date(2026, 8, 15)),
    ("15 aout 2026", None, date(2026, 8, 15)),
    ("4 janv. 2027", None, date(2027, 1, 4)),
    ("20 Dec 2026", None, date(2026, 12, 20)),
    ("20-Dec-2026", None, date(2026, 12, 20)),
    ("December 20, 2026", None, date(2026, 12, 20)),
    ("Dec. 20th, 2026", None, date(2026, 12, 20)),
    ("1st March 2027", None, date(2027, 3, 1)),
    ("lundi 21 DÉCEMBRE 2026", None, date(2026, 12, 21)),
    ("A regler avant le 18 janvier 2027", None, date(2027, 1, 18)),
    ("Date : 11/12/2026 Echeance : 10/01/2027", None, date(2026, 12, 11)),
    ("31/02/2026", None, None),
    ("32/01/2026", None, None),
    ("2026-13-01", None, None),
    ("21 foo 2026", None, None),
    ("01/01/1800", None, None),
    ("", None, None),
    (None, None, None),
    ("12345678", None, None),
]


@pytest.mark.parametrize("s,country,expected", DATES)
def test_parse_date(s, country, expected):
    assert parse_date(s, country=country) == expected


def test_parse_date_passthrough():
    assert parse_date(date(2026, 1, 2)) == date(2026, 1, 2)


@pytest.mark.parametrize("s,expected", [("03/04/2026", True), ("09/12/2026", True), ("13/04/2026", False),
                                        ("04/04/2026", False), ("2026-03-04", False), ("4 March 2026", False)])
def test_date_is_ambiguous(s, expected):
    assert date_is_ambiguous(s) is expected


@pytest.mark.parametrize("value,expected", [
    (D("1234.5"), "1234.50"), (D("0.005"), "0.01"), (D("2.675"), "2.68"), (D("-0.004"), "0.00"),
    (D("-1.005"), "-1.01"), (D("1E+2"), "100.00"), (None, None), (D("NaN"), None), ("1 234,50", "1234.50"),
])
def test_fmt_amount(value, expected):
    assert fmt_amount(value) == expected


@pytest.mark.parametrize("value,expected", [(date(2026, 1, 2), "2026-01-02"), ("2026-01-02", "2026-01-02"),
                                            ("x", None), (None, None), (5, None)])
def test_fmt_date(value, expected):
    assert fmt_date(value) == expected


@pytest.mark.parametrize("s", [
    "1" + " 1" * 5000, "1," * 5000, "(" * 5000, "€" * 5000, "a" * 100000,
])
def test_amount_hostile_inputs_fast(s):
    t = time.perf_counter()
    parse_amount(s)
    parse_price(s)
    assert time.perf_counter() - t < 0.5


@pytest.mark.parametrize("s", ["1" * 100000, "12 " * 50000, "decembre " * 20000, "1/" * 50000, "a1 " * 50000])
def test_date_and_currency_hostile_inputs_fast(s):
    t = time.perf_counter()
    parse_date(s)
    date_is_ambiguous(s)
    detect_currency(s)
    assert time.perf_counter() - t < 1.0


# --- review rework: invisible characters, glued currency codes, ambiguous prices ----------------

def test_strip_invisible_and_flag():
    from agent.normalize import has_invisible, strip_invisible
    s = "app\u200broved\u00ad che\u2060ck \ufeff1\u200d234 \u202eabc\U000e0041"
    assert strip_invisible(s) == "approved check 1234 abc"
    assert has_invisible(s) and not has_invisible("plain é text")
    assert strip_invisible("") == "" and not has_invisible("")


@pytest.mark.parametrize("s,want", [("EUR1,212.50", "1212.50"), ("1 212,50EUR", "1212.50"), ("USD1,145.00", "1145.00"),
                                    ("1\u200b234,50", "1234.50"), ("EUROS 12,00", "12.00")])
def test_amount_with_glued_code_or_invisible_chars(s, want):
    assert parse_amount(s) == D(want)


def test_glued_letters_are_not_a_currency():
    assert parse_amount("XEUR12") is None and parse_amount("12EURO5") is None


def test_price_comma_three_digits_needs_a_hint():
    assert parse_price("17,835") is None
    assert parse_price("17,835", "fr") == D("17.835") and parse_price("17,835", "en") == D("17835")
    assert parse_price("4.785") == D("4.785") and parse_amount("17,835") == D("17835")


@pytest.mark.parametrize("s,want", [("2 mars 26", date(2026, 3, 2)), ("20 Dec 26", date(2026, 12, 20)),
                                    ("le 2 mars 2026", date(2026, 3, 2))])
def test_month_name_with_two_digit_year(s, want):
    assert parse_date(s) == want


def test_month_name_followed_by_a_time_is_not_a_year():
    assert parse_date("15 mai 12h30") is None


@pytest.mark.parametrize("v", [D("1E+15"), D("1E+30"), 1e30, D("123456789012345678901234567.5")])
def test_fmt_amount_absurd_values_give_none(v):
    assert fmt_amount(v) is None
