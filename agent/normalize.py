"""Amounts, quantities, currencies and dates (ARCHITECTURE section 10, ticket T05).

Pure functions. None of them raise on bad input: they return ``None`` instead. All regexes are
linear (no nested quantifiers over overlapping classes) and inputs are length-capped, so hostile
strings cannot cause catastrophic backtracking.
"""
from __future__ import annotations

import re
import unicodedata
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

__all__ = [
    "INVISIBLE_CHARS",
    "strip_invisible",
    "has_invisible",
    "parse_amount",
    "parse_quantity",
    "parse_price",
    "detect_currency",
    "parse_date",
    "date_is_ambiguous",
    "fmt_amount",
    "fmt_date",
]

# Characters that render as nothing (zero-width spaces and joiners, word joiner, invisible
# operators, BOM, soft hyphen, bidi controls, Mongolian vowel separator, combining grapheme joiner,
# Hangul fillers). Attackers put them inside words ("app\u200broved") to defeat keyword checks and
# inside numbers ("1\u200b234,50"). Every module that produces text removes them with
# :func:`strip_invisible`; :func:`has_invisible` tells whether some were present (a hidden-content
# signal for T10).
INVISIBLE_CHARS = (
    "\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b\u180c\u180d\u180e\u180f"
    "\u200b\u200c\u200d\u200e\u200f\u202a\u202b\u202c\u202d\u202e"
    "\u2060\u2061\u2062\u2063\u2064\u2066\u2067\u2068\u2069\u206a\u206b\u206c\u206d\u206e\u206f"
    "\u3164\ufeff\uffa0"
)
_INVISIBLE_TABLE = {ord(c): None for c in INVISIBLE_CHARS}
_INVISIBLE_RE = re.compile("[" + INVISIBLE_CHARS + "\U000e0000-\U000e007f]")


def strip_invisible(text: str) -> str:
    """Remove zero-width / invisible formatting characters (and Unicode tag characters)."""
    if not text:
        return text
    if _INVISIBLE_RE.search(text) is None:
        return text
    return _INVISIBLE_RE.sub("", text)


def has_invisible(text: str) -> bool:
    """True when ``text`` holds at least one character removed by :func:`strip_invisible`."""
    return bool(text) and _INVISIBLE_RE.search(text) is not None


_MAX_NUMBER_LEN = 64
_MAX_DATE_LEN = 200
_MAX_CURRENCY_SCAN = 200_000
_MAX_INT_DIGITS = 15  # a bill above 10^15 is not a bill
_CENT = Decimal("0.01")
_MAX_OUTPUT = Decimal(10) ** _MAX_INT_DIGITS  # fmt_amount gives None at or above this

# Spaces that are used as thousands separators: normal, no-break, narrow no-break, thin, figure,
# punctuation, hair, en/em spaces, plus apostrophes (Swiss style 1'234.50).
_SPACE_CHARS = " \u00a0\u202f\u2009\u2007\u2008\u200a\u2002\u2003\u2004\u2005\u2006\t"
_APOSTROPHES = "'\u2019\u02bc"
_MINUS_CHARS = "-\u2212\u2012\u2013\u2014\ufe63\uff0d"

# Currency markers removed before parsing a number (longest first).
_CURRENCY_TOKEN_RE = re.compile(
    r"(?i)(?:US\$|CA\$|C\$|A\$|AU\$|NZ\$|HK\$|S\$|R\$|\$|€|£|¥|₹|₣|"
    r"(?<![A-Za-z])(?:EUROS?|EUR|USD|GBP|CHF|CAD|AUD|JPY|CNY|SEK|NOK|DKK|PLN|CZK|HUF|INR|MAD|TND|"
    r"XOF|ZAR|NZD|HKD|SGD|BRL|MXN|TRY|RON|BGN)(?![A-Za-z]))"
)

# Shape of what is left once signs, currency and spaces are handled.
_SPACED_RE = re.compile(r"\d{1,3}(?: \d{3})+(?:[.,]\d+)?")
_PLAIN_RE = re.compile(r"\d[\d.,]*")


def _to_decimal(value: object) -> Decimal | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            return None
        return Decimal(repr(value))
    return None


def _parse_number(s: object, hint: str | None, kind: str) -> Decimal | None:
    """Shared parser. ``kind`` is "amount" or "price" (prices keep 3+ decimals like 4.785)."""
    direct = _to_decimal(s)
    if direct is not None or not isinstance(s, str):
        return direct
    if len(s) > 4 * _MAX_NUMBER_LEN:
        return None
    text = strip_invisible(unicodedata.normalize("NFKC", s)).strip()
    if not text or len(text) > _MAX_NUMBER_LEN:
        return None
    if hint is not None:
        hint = hint.lower()[:2]
        if hint not in ("fr", "en"):
            hint = None

    negative = False
    # Accounting negatives: (185.00)
    if text.startswith("(") and text.endswith(")"):
        negative = True
        text = text[1:-1].strip()
    text = _CURRENCY_TOKEN_RE.sub(" ", text).strip()
    # Leading or trailing sign (unicode minus too); a sign may sit before or after the currency.
    if text and text[0] in _MINUS_CHARS:
        negative = True
        text = text[1:].strip()
    elif text.startswith("+"):
        text = text[1:].strip()
    if text and text[-1] in _MINUS_CHARS:
        negative = True
        text = text[:-1].strip()
    if text.startswith("(") and text.endswith(")"):
        negative = True
        text = text[1:-1].strip()
    if not text:
        return None
    # Normalise every kind of space or apostrophe to a single plain space.
    for ch in _SPACE_CHARS + _APOSTROPHES:
        if ch in text:
            text = text.replace(ch, " ")
    text = re.sub(r" +", " ", text).strip()

    if " " in text:
        if not _SPACED_RE.fullmatch(text):
            return None
        text = text.replace(" ", "")
        # With space-grouped thousands, the only other separator is the decimal one.
        if "," in text:
            text = text.replace(",", ".")
        return _finish(text, negative)
    if not _PLAIN_RE.fullmatch(text):
        return None

    dots, commas = text.count("."), text.count(",")
    if dots and commas:
        last = max(text.rfind("."), text.rfind(","))
        dec_sep = text[last]
        thou_sep = "," if dec_sep == "." else "."
        if text.count(dec_sep) != 1:
            return None
        int_part, frac = text[:last], text[last + 1:]
        if not frac or not _valid_grouping(int_part, thou_sep):
            return None
        return _finish(int_part.replace(thou_sep, "") + "." + frac, negative)

    if not dots and not commas:
        return _finish(text, negative)

    sep = "." if dots else ","
    parts = text.split(sep)
    if any(p == "" for p in parts):
        return None
    if len(parts) > 2:
        # Several identical separators can only be thousands: 1.234.567 / 1,234,567.
        if not _valid_grouping(text, sep):
            return None
        return _finish(text.replace(sep, ""), negative)

    int_part, frac = parts
    if len(frac) != 3 or int_part == "0" or len(int_part) > 3:
        # Not a thousands group: it is the decimal separator (0,785 / 12,50 / 1234,567).
        return _finish(int_part + "." + frac, negative)
    # Exactly one separator followed by exactly three digits: ambiguous (1,234 / 1.234).
    if hint == "fr":
        decimal_sep = ","
    elif hint == "en":
        decimal_sep = "."
    elif kind == "price":
        # Unit prices often carry 3 decimals with a dot (4.785). A comma followed by 3 digits is
        # a decimal comma for a French vendor (17,835 EUR) but thousands for an English one:
        # without a hint we do not guess.
        if sep == ",":
            return None
        decimal_sep = "."
    else:
        decimal_sep = ""  # amounts: thousands (ticket rule)
    if sep == decimal_sep:
        return _finish(int_part + "." + frac, negative)
    return _finish(int_part + frac, negative)


def _valid_grouping(int_part: str, sep: str) -> bool:
    groups = int_part.split(sep)
    if not groups[0] or len(groups[0]) > 3 or not groups[0].isdigit():
        return False
    return all(len(g) == 3 and g.isdigit() for g in groups[1:])


def _finish(numeric: str, negative: bool) -> Decimal | None:
    int_part = numeric.split(".", 1)[0]
    if len(int_part.lstrip("0")) > _MAX_INT_DIGITS:
        return None
    try:
        value = Decimal(numeric)
    except InvalidOperation:
        return None
    if not value.is_finite():
        return None
    if negative and value != 0:
        value = -value
    return value


def parse_amount(s: object, hint: str | None = None) -> Decimal | None:
    """Parse a printed amount. ``hint`` ("fr" or "en") resolves ``1,234`` / ``1.234``.

    Without a hint, one separator followed by exactly three digits means thousands.
    The value is returned exactly as printed (not rounded); use :func:`fmt_amount` for output.
    """
    return _parse_number(s, hint, "amount")


def parse_price(s: object, hint: str | None = None) -> Decimal | None:
    """Like :func:`parse_amount` but keeps every decimal; without a hint ``4.785`` is 4.785 and
    ``17,835`` is ``None`` (ambiguous: pass ``hint="fr"`` for French documents)."""
    return _parse_number(s, hint, "price")


def parse_quantity(s: object, hint: str | None = None) -> Decimal | None:
    """Quantities follow the same rules as unit prices."""
    return _parse_number(s, hint, "price")


# --- Currency ---------------------------------------------------------------------------------

_ISO_CODES = (
    "EUR USD GBP CHF CAD AUD JPY CNY SEK NOK DKK PLN CZK HUF INR MAD TND XOF ZAR NZD HKD SGD "
    "BRL MXN TRY RON BGN"
).split()
_CURRENCY_SCAN_RE = re.compile(
    r"(US\$|CA\$|C\$|AU\$|A\$|NZ\$|HK\$|S\$|R\$|\$|€|£|¥|₹)"
    r"|(?<![A-Za-z])(" + "|".join(_ISO_CODES) + r")(?![A-Za-z])"
    r"|\b(euros?|dollars? US|US dollars?)\b",
    re.IGNORECASE,
)
_SYMBOL_TO_ISO = {
    "US$": "USD", "$": "USD", "CA$": "CAD", "C$": "CAD", "AU$": "AUD", "A$": "AUD",
    "NZ$": "NZD", "HK$": "HKD", "S$": "SGD", "R$": "BRL", "€": "EUR", "£": "GBP", "¥": "JPY",
    "₹": "INR",
}


def detect_currency(text: object) -> str | None:
    """Return the ISO code of the currency used in ``text`` (most frequent; first on a tie)."""
    if not isinstance(text, str) or not text:
        return None
    text = text[:_MAX_CURRENCY_SCAN]
    counts: dict[str, int] = {}
    first: dict[str, int] = {}
    for m in _CURRENCY_SCAN_RE.finditer(text):
        sym, code, word = m.group(1), m.group(2), m.group(3)
        if sym:
            iso = _SYMBOL_TO_ISO.get(sym.upper()) or _SYMBOL_TO_ISO.get(sym)
        elif code:
            # Only upper-case ISO codes count ("eur" in a word list is not a currency marker).
            if code != code.upper():
                continue
            iso = code
        else:
            iso = "EUR" if word.lower().startswith("euro") else "USD"
        if not iso:
            continue
        counts[iso] = counts.get(iso, 0) + 1
        first.setdefault(iso, m.start())
    if not counts:
        return None
    return min(counts, key=lambda c: (-counts[c], first[c]))


# --- Dates ------------------------------------------------------------------------------------

_MONTHS = {
    # French
    "janvier": 1, "janv": 1, "jan": 1,
    "fevrier": 2, "fevr": 2, "fev": 2, "feb": 2, "february": 2,
    "mars": 3, "mar": 3, "march": 3,
    "avril": 4, "avr": 4, "apr": 4, "april": 4,
    "mai": 5, "may": 5,
    "juin": 6, "jun": 6, "june": 6,
    "juillet": 7, "juil": 7, "jul": 7, "july": 7,
    "aout": 8, "aou": 8, "aug": 8, "august": 8,
    "septembre": 9, "sept": 9, "sep": 9, "september": 9,
    "octobre": 10, "oct": 10, "october": 10,
    "novembre": 11, "nov": 11, "november": 11,
    "decembre": 12, "dec": 12, "december": 12,
    "january": 1,
}
_ISO_DATE_RE = re.compile(r"(?<!\d)(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?!\d)")
_NUM_DATE_RE = re.compile(r"(?<!\d)(\d{1,2})([/.\-])(\d{1,2})\2(\d{4}|\d{2})(?!\d)")
_DAY_MONTH_RE = re.compile(
    r"(?<![\w])(\d{1,2})(?:er|st|nd|rd|th|e)?[ .\-/]{0,3}([a-z]{3,9})\.?[ .,\-/]{0,3}(\d{4}|\d{2})(?![\d:h])"
)
_MONTH_DAY_RE = re.compile(
    r"(?<![\w])([a-z]{3,9})\.?[ ]{0,3}(\d{1,2})(?:st|nd|rd|th)?[ ]{0,2},?[ ]{0,3}(\d{4})(?!\d)"
)


def _fold(s: str) -> str:
    s = unicodedata.normalize("NFKD", s)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    return s.lower()


def _year(y: str) -> int:
    value = int(y)
    if len(y) == 2:
        value += 2000 if value < 70 else 1900
    return value


def _mk(y: int, m: int, d: int) -> date | None:
    if not 1990 <= y <= 2100:
        return None
    try:
        return date(y, m, d)
    except ValueError:
        return None


def _numeric(a: int, b: int, y: int, country: str | None) -> date | None:
    us = (country or "").upper() in ("US", "USA")
    first = _mk(y, a, b) if us else _mk(y, b, a)
    if first is not None:
        return first
    # The country's order is impossible (e.g. 18/12 for a US vendor): the other order is the only
    # valid reading, so it is not ambiguous.
    return _mk(y, b, a) if us else _mk(y, a, b)


def parse_date(s: object, country: str | None = None) -> date | None:
    """Parse the first date found in ``s``.

    Numeric dates are day/month unless ``country`` is "US" (month/day). Month names in French
    (with or without accents) and English, abbreviated or not, ``1er`` / ``1st`` ordinals.
    """
    if isinstance(s, datetime):
        return s.date()
    if isinstance(s, date):
        return s
    if not isinstance(s, str) or not s.strip():
        return None
    text = _fold(strip_invisible(s.strip()[:_MAX_DATE_LEN]))
    candidates: list[tuple[int, date]] = []

    for m in _ISO_DATE_RE.finditer(text):
        d = _mk(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        if d:
            candidates.append((m.start(), d))
            break
    for m in _NUM_DATE_RE.finditer(text):
        d = _numeric(int(m.group(1)), int(m.group(3)), _year(m.group(4)), country)
        if d:
            candidates.append((m.start(), d))
            break
    for m in _DAY_MONTH_RE.finditer(text):
        month = _MONTHS.get(m.group(2))
        if month:
            d = _mk(_year(m.group(3)), month, int(m.group(1)))
            if d:
                candidates.append((m.start(), d))
                break
    for m in _MONTH_DAY_RE.finditer(text):
        month = _MONTHS.get(m.group(1))
        if month:
            d = _mk(int(m.group(3)), month, int(m.group(2)))
            if d:
                candidates.append((m.start(), d))
                break
    if not candidates:
        return None
    return min(candidates, key=lambda c: c[0])[1]


def date_is_ambiguous(s: object) -> bool:
    """True when ``s`` holds a numeric date valid both as day/month and month/day, with
    different results (03/04/2026). Callers then decide with the vendor country or the language."""
    if not isinstance(s, str):
        return False
    m = _NUM_DATE_RE.search(_fold(s[:_MAX_DATE_LEN]))
    if not m:
        return False
    a, b, y = int(m.group(1)), int(m.group(3)), _year(m.group(4))
    return a != b and _mk(y, a, b) is not None and _mk(y, b, a) is not None


# --- Output formats ---------------------------------------------------------------------------

def fmt_amount(value: object) -> str | None:
    """``Decimal("1234.5")`` -> ``"1234.50"`` (half up). ``None``, non-finite or absurd values
    (10^15 and above) -> ``None``. Never raises."""
    if isinstance(value, str):
        value = parse_amount(value)
    d = _to_decimal(value)
    if d is None or abs(d) >= _MAX_OUTPUT:
        return None  # no bill is that large: an absurd value is dropped, never an exception
    try:
        q = d.quantize(_CENT, rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return None
    if q == 0:
        q = Decimal("0.00")  # never "-0.00"
    return format(q, "f")


def fmt_date(value: object) -> str | None:
    """``date`` (or a parseable string) -> ``"YYYY-MM-DD"``; anything else -> ``None``."""
    if isinstance(value, datetime):
        value = value.date()
    if isinstance(value, str):
        value = parse_date(value)
    if isinstance(value, date):
        return value.isoformat()
    return None
