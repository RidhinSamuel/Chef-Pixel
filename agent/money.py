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
    "MAX_MONEY",
]

_CENT = Decimal("0.01")
_HUNDRED = Decimal(100)
# No quantity, price, rate or amount on a bill reaches 10^15. Larger values are refused with
# ValueError (they would also overflow Decimal's 28-digit precision when quantized).
MAX_MONEY = Decimal(10) ** 15


def _dec(x: object) -> Decimal:
    if isinstance(x, bool):
        raise TypeError("bool is not a number")
    if isinstance(x, float):
        # ARCHITECTURE 10: Decimal everywhere. A float here means float arithmetic happened
        # upstream (0.1 + 0.2), which must fail loudly rather than be rounded away.
        raise TypeError("float is not accepted for money, use Decimal")
    if isinstance(x, Decimal):
        d = x
    elif isinstance(x, int):
        d = Decimal(x)
    elif isinstance(x, str):
        try:
            d = Decimal(x.strip())
        except InvalidOperation as exc:
            raise ValueError(f"not a number: {x!r}") from exc
    else:
        raise TypeError(f"not a number: {type(x).__name__}")
    if not d.is_finite():
        raise ValueError("not a finite number")
    if abs(d) >= MAX_MONEY:
        raise ValueError("number out of range")
    return d


def round2(x: object) -> Decimal:
    """Round half up (away from zero) to 2 decimals: 0.005 -> 0.01, 2.675 -> 2.68.

    Raises ``TypeError`` for floats and non-numbers, ``ValueError`` for non-finite, unparseable
    or absurd (>= 10^15) values."""
    try:
        return _dec(x).quantize(_CENT, rounding=ROUND_HALF_UP)
    except InvalidOperation as exc:  # pragma: no cover - _dec bounds the magnitude
        raise ValueError("number out of range") from exc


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
    """(untaxed, tax, total) by the per-line method. Lines without a rate use ``default_rate``.

    Raises ``ValueError`` when a line has no rate at all or a value is not a usable number
    (``TypeError`` for floats)."""
    try:
        dr = None if default_rate is None else _dec(default_rate)
        untaxed = Decimal("0.00")
        tax = Decimal("0.00")
        for line in lines:
            amount = line_amount(line.qty, line.unit_price)
            untaxed += amount
            tax += line_tax(amount, _line_rate(line, dr))
        total = untaxed + tax
        if abs(total) >= MAX_MONEY:
            raise ValueError("total out of range")
        return untaxed, tax, total
    except InvalidOperation as exc:
        raise ValueError(f"cannot compute totals: {type(exc).__name__}") from exc


def _eq(printed: Decimal | None, computed: Decimal, allow_sign_flip: bool) -> bool:
    if printed is None:
        return True
    p = round2(printed)
    return p == computed or (allow_sign_flip and p == -computed)


def _resolve_rates(doc: "ExtractedDoc", caller_rate: object = None) -> tuple[Decimal | None, str | None]:
    """The rate to use for lines that carry none, or an error message.

    Only a rate printed on the document (``doc.tax_rate`` or the single rate other lines carry)
    or given by the caller is used here. When none is printed, ``infer_rate`` (called by validation)
    may set ``doc.tax_rate`` to the single known rate that reproduces the printed tax exactly."""
    line_rates = {_dec(l.tax_rate) for l in doc.lines if l.tax_rate is not None}
    missing = any(l.tax_rate is None for l in doc.lines)
    if not missing:
        return None, None
    printed = doc.tax_rate if doc.tax_rate is not None else caller_rate
    if printed is not None:
        if len(line_rates) > 1:
            return None, "mixed tax rates but some lines carry no rate"
        if line_rates and _dec(printed) not in line_rates:
            return None, "the document rate differs from the rate printed on lines"
        return _dec(printed), None
    if len(line_rates) == 1:
        return next(iter(line_rates)), None
    if len(line_rates) > 1:
        return None, "mixed tax rates but some lines carry no rate"
    return None, "no tax rate printed"


# VAT rates in use (France first: 20, 10, 5.5, 2.1; then other EU and common rates). A rate is only
# ever inferred from this closed list, never computed freely from tax / untaxed.
KNOWN_RATES = tuple(Decimal(r) for r in (
    "20", "10", "5.5", "2.1", "0", "21", "19", "18", "16", "15", "12", "8", "7", "6", "5", "25", "22",
    "23", "24", "17", "13", "14", "9", "4", "3", "27", "8.1", "2.6", "3.8", "8.5", "13.5", "9.5"))


def infer_rate(doc: "ExtractedDoc") -> Decimal | None:
    """The one known VAT rate that reproduces the document when no rate is printed, else None.

    Only for a document whose lines carry no rate and which prints no rate of its own, but prints
    its tax and total. A candidate rate is kept when, with the ERP's per-line method, it gives
    exactly the printed tax (and the printed untaxed and total, when printed). The result is used
    only if exactly one candidate fits: when several fit (tiny amounts) or none does, None, and the
    document stays unvalidated (review).
    """
    try:
        if not doc.lines or doc.total is None or doc.tax is None or doc.tax_rate is not None:
            return None
        if any(l.tax_rate is not None for l in doc.lines):
            return None
        sign = doc.doc_type == "credit_note"
        fits = []
        for r in KNOWN_RATES:
            untaxed, tax, total = compute_totals(doc.lines, r)
            if _eq(doc.tax, tax, sign) and _eq(doc.untaxed, untaxed, sign) and _eq(doc.total, total, sign):
                fits.append(r)
        return fits[0] if len(fits) == 1 else None
    except (TypeError, ValueError, InvalidOperation, ArithmeticError):
        return None


def totals_ok(doc: "ExtractedDoc", rate: object = None) -> tuple[bool, str]:
    """Check the printed figures against the per-line method, exact to the cent.

    Printed line totals, ``untaxed``, ``tax`` and ``total`` must equal the computed ones (those
    printed; ``total`` is required). For credit notes printed with negative amounts, a sign flip of
    the whole document is accepted.

    Lines without a rate use, in order: ``doc.tax_rate`` (the single rate printed on the
    document), ``rate`` (given by the caller), the single rate the other lines carry. No rate is
    ever inferred from the printed tax, with one exception: a printed tax of exactly 0 with no
    rate anywhere means a 0 % rate.
    """
    try:
        if not doc.lines:
            return False, "no invoice lines"
        if doc.total is None:
            return False, "no total printed"
        sign_flip = doc.doc_type == "credit_note"
        default_rate, err = _resolve_rates(doc, rate)
        inferred_note = ""
        if err == "no tax rate printed" and doc.tax is not None and round2(doc.tax) == 0:
            default_rate, err = Decimal(0), None
            inferred_note = " (no rate printed, tax printed as 0)"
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
    except (TypeError, ValueError, InvalidOperation, ArithmeticError) as exc:
        return False, f"cannot check totals: {exc or type(exc).__name__}"
