"""Supplemental regression tests for Chef-Pixel.

These tests are intentionally separate from the existing test modules. They focus on
edge conditions that are useful to exercise locally without changing application code.
"""
from __future__ import annotations

from decimal import Decimal as D

import pytest

from agent.models import ExtractedDoc, Line
from agent.money import MAX_MONEY, compute_totals, totals_ok
from agent.normalize import parse_date


def test_compute_totals_accepts_one_shot_generator():
    """A generator should be consumed once and produce the same totals as a list."""
    rows = [
        Line("steel", D("2"), D("10.005"), D("20")),
        Line("delivery", D("1"), D("5"), D("5.5")),
    ]

    expected = compute_totals(rows)
    actual = compute_totals(line for line in rows)

    assert actual == expected
    assert actual == (D("25.01"), D("4.28"), D("29.29"))  # per-line tax: 4.00 + 0.28


def test_compute_totals_empty_iterable_is_zero():
    assert compute_totals([]) == (D("0.00"), D("0.00"), D("0.00"))
    assert compute_totals(iter(())) == (D("0.00"), D("0.00"), D("0.00"))


def test_compute_totals_rejects_aggregate_total_at_money_limit():
    """Each input can be below the cap while their aggregate reaches the cap."""
    rows = [
        Line("a", D("1"), MAX_MONEY / 2, D("0")),
        Line("b", D("1"), MAX_MONEY / 2, D("0")),
    ]
    with pytest.raises(ValueError, match="total out of range"):
        compute_totals(rows)


def test_totals_ok_checks_total_when_other_printed_figures_are_missing():
    doc = ExtractedDoc(
        doc_type="invoice",
        lines=[Line("part", D("2"), D("10"), D("20"))],
        untaxed=None,
        tax=None,
        total=D("24"),
    )
    assert totals_ok(doc)[0] is True


def test_totals_ok_does_not_mutate_document_or_lines():
    line = Line("part", D("2"), D("10"), D("20"), D("20.00"))
    doc = ExtractedDoc(
        doc_type="invoice",
        lines=[line],
        untaxed=D("20.00"),
        tax=D("4.00"),
        total=D("24.00"),
    )
    before = (
        line.qty,
        line.unit_price,
        line.tax_rate,
        line.line_total,
        doc.untaxed,
        doc.tax,
        doc.total,
        doc.notes.copy(),
    )

    assert totals_ok(doc)[0] is True

    after = (
        line.qty,
        line.unit_price,
        line.tax_rate,
        line.line_total,
        doc.untaxed,
        doc.tax,
        doc.total,
        doc.notes.copy(),
    )
    assert after == before


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("01/01/69", "2069-01-01"),
        ("01/01/70", "None"),  # 1970 is outside the accepted 1990-2100 range
        ("31/12/99", "1999-12-31"),
        ("01/01/00", "2000-01-01"),
    ],
)
def test_two_digit_date_year_pivot_boundaries(raw, expected):
    """Two-digit years: 00-69 are 20xx, 70-99 are 19xx; years before 1990 are rejected."""
    assert str(parse_date(raw)) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "29/02/1900",  # century year not divisible by 400
        "29/02/2100",  # century year not divisible by 400
        "31/04/2026",
        "00/12/2026",
        "12/00/2026",
    ],
)
def test_invalid_calendar_dates_are_rejected(raw):
    assert parse_date(raw) is None
