"""Money math exactly as the ERP does it (POLICY section 2, ARCHITECTURE section 10, ticket T05).

Line amount = round(qty x unit_price). Line tax = round(line amount x rate / 100).
Tax = sum of line taxes. Total = untaxed + tax. Rounding is half up to 2 decimals.
"""
from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import TYPE_CHECKING, Iterable

if TYPE_CHECKING:  # pragma: no cover
    from .models import ExtractedDoc, Line

__all__ = [
    "round2",
    "line_amount",
    "line_tax",
    "compute_totals",
    "totals_ok",
    "COMMON_TAX_RATES",
]

_CENT = Decimal("0.01")
_HUNDRED = Decimal(100)
# Used only when a document prints no rate at all: a rate is accepted if the per-line method with
# it reproduces the printed tax exactly. French, then other EU/UK rates.
COMMON_TAX_RATES = tuple(Decimal(r) for r in ("20", "10", "5.5", "2.1", "0", "8.5", "21", "19", "7", "6", "9", "12", "13", "15", "16", "17", "18", "22", "23", "24", "25", "5"))


def _dec(x: object) -> Decimal:
    if isinstance(x, bool):
        raise TypeError("bool is not a number")
    if isinstance(x, Decimal):
        d = x
    elif isinstance(x, int):
        d = Decimal(x)
    elif isinstance(x, float):
        d = Decimal(repr(x))  # 2.675 -> Decimal("2.675"), not the binary expansion
    elif isinstance(x, str):
        try:
            d = Decimal(x.strip())
        except InvalidOperation as exc:
            raise ValueError(f"not a number: {x!r}") from exc
    else:
        raise TypeError(f"not a number: {type(x).__name__}")
    if not d.is_finite():
        raise ValueError("not a finite number")
    return d


def round2(x: object) -> Decimal:
    """Round half up (away from zero) to 2 decimals: 0.005 -> 0.01, 2.675 -> 2.68."""
    return _dec(x).quantize(_CENT, rounding=ROUND_HALF_UP)


def line_amount(qty: object, price: object) -> Decimal:
    return round2(_dec(qty) * _dec(price))


def line_tax(amount: object, rate: object) -> Decimal:
    """``rate`` is a percentage (20 for 20 %)."""
    return round2(_dec(amount) * _dec(rate) / _HUNDRED)


def _line_rate(line: "Line", default_rate: Decimal | None) -> Decimal:
    rate = line.tax_rate if line.tax_rate is not None else default_rate
    if rate is None:
        raise ValueError("a line has no tax rate and no document rate was given")
    return _dec(rate)


def compute_totals(lines: Iterable["Line"], default_rate: object = None) -> tuple[Decimal, Decimal, Decimal]:
    """(untaxed, tax, total) by the per-line method. Lines without a rate use ``default_rate``;
    raises ``ValueError`` when a line has no rate at all."""
    dr = None if default_rate is None else _dec(default_rate)
    untaxed = Decimal("0.00")
    tax = Decimal("0.00")
    for line in lines:
        amount = line_amount(line.qty, line.unit_price)
        untaxed += amount
        tax += line_tax(amount, _line_rate(line, dr))
    return untaxed, tax, untaxed + tax


def _eq(printed: Decimal | None, computed: Decimal, allow_sign_flip: bool) -> bool:
    if printed is None:
        return True
    p = round2(printed)
    return p == computed or (allow_sign_flip and p == -computed)


def _resolve_rates(doc: "ExtractedDoc") -> tuple[Decimal | None, str | None]:
    """The rate to use for lines that carry none, or an error message."""
    line_rates = {_dec(l.tax_rate) for l in doc.lines if l.tax_rate is not None}
    missing = any(l.tax_rate is None for l in doc.lines)
    if not missing:
        return None, None
    if doc.tax_rate is not None:
        if len(line_rates) > 1:
            return None, "mixed tax rates but some lines carry no rate"
        return _dec(doc.tax_rate), None
    if len(line_rates) == 1:
        return next(iter(line_rates)), None
    if len(line_rates) > 1:
        return None, "mixed tax rates but some lines carry no rate"
    return None, "no tax rate printed"


def totals_ok(doc: "ExtractedDoc") -> tuple[bool, str]:
    """Check the printed figures against the per-line method, exact to the cent.

    Printed line totals, ``untaxed``, ``tax`` and ``total`` must equal the computed ones (those
    printed; ``total`` is required). For credit notes printed with negative amounts, a sign flip of
    the whole document is accepted.
    """
    try:
        if not doc.lines:
            return False, "no invoice lines"
        if doc.total is None:
            return False, "no total printed"
        sign_flip = doc.doc_type == "credit_note"
        default_rate, err = _resolve_rates(doc)
        inferred_note = ""
        if err == "no tax rate printed":
            # No rate anywhere: accept a common rate only if it reproduces the printed tax exactly.
            if doc.tax is None:
                return False, "no tax rate and no tax amount printed"
            for rate in COMMON_TAX_RATES:
                _, tax, _ = compute_totals(doc.lines, rate)
                if _eq(doc.tax, tax, sign_flip):
                    default_rate, err = rate, None
                    inferred_note = f" (tax rate {rate}% inferred)"
                    break
            else:
                return False, "no tax rate printed and no common rate gives the printed tax"
        if err:
            return False, err

        for i, line in enumerate(doc.lines, 1):
            amount = line_amount(line.qty, line.unit_price)
            if not _eq(line.line_total, amount, sign_flip):
                return False, f"line {i}: printed {round2(line.line_total)} but qty x price gives {amount}"
        untaxed, tax, total = compute_totals(doc.lines, default_rate)
        if not _eq(doc.untaxed, untaxed, sign_flip):
            return False, f"untaxed printed {round2(doc.untaxed)} but lines sum to {untaxed}"
        if not _eq(doc.tax, tax, sign_flip):
            return False, f"tax printed {round2(doc.tax)} but per-line tax gives {tax}"
        if not _eq(doc.total, total, sign_flip):
            return False, f"total printed {round2(doc.total)} but untaxed + tax gives {total}"
        # The printed figures must also agree with each other (when all three are printed).
        if doc.untaxed is not None and doc.tax is not None:
            if round2(doc.untaxed) + round2(doc.tax) != round2(doc.total):
                return False, "printed untaxed + tax does not equal printed total"
        return True, "totals follow the per-line method" + inferred_note
    except (TypeError, ValueError, InvalidOperation) as exc:
        return False, f"cannot check totals: {exc}"
