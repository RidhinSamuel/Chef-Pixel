"""Tier 1 extraction: regex and table parsing on local text, no model (ARCHITECTURE section 8, T06).

``extract_facts(email, docs)`` returns an :class:`ExtractedDoc` with ``tier="regex"``. Everything is
generic (French and English labels, many layouts), nothing is written for the sample emails.

Layouts understood for invoice lines:
- delimited rows (``|``, ``;``, tabs or 2+ spaces), with or without a header row;
- labelled blocks (``1. Item`` then ``Quantity: 3 Unit price: 6.175 Line total: $18.53``);
- inline rows (``Item: 5 x 185.00 = 925.00``).

Every regex is linear (bounded repetitions, no nested quantifiers over overlapping classes) and the
text is capped, so a hostile document cannot cause catastrophic backtracking.
"""
from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable

from . import money
from .models import Document, Email, ExtractedDoc, Line
from .normalize import detect_currency, parse_amount, parse_date, parse_price, strip_invisible

__all__ = [
    "extract_facts",
    "parse_document",
    "fold",
    "ref_key",
    "ocr_ref_key",
    "canonical_ref",
    "iban_valid",
    "find_ibans",
    "looks_like_invoice",
    "number_hint",
]

log = logging.getLogger(__name__)

MAX_TEXT = 200_000  # characters of one document parsed
MAX_LINES = 4_000  # lines of one document parsed
MAX_ITEM_LINES = 300
CONFIDENCE_VALID = 1.0
CONFIDENCE_INVALID = 0.4

# ------------------------------------------------------------------------------------------------
# Text helpers
# ------------------------------------------------------------------------------------------------


_FOLD_CACHE: dict[str, str] = {}


def _fold_char(ch: str) -> str:
    out = _FOLD_CACHE.get(ch)
    if out is None:
        d = unicodedata.normalize("NFKD", ch)
        base = "".join(c for c in d if not unicodedata.combining(c))
        if len(base) != 1:
            base = ch
        low = base.lower()
        out = low if len(low) == 1 else base
        if out in "\u2019\u02bc\u2018":
            out = "'"
        if len(_FOLD_CACHE) < 50_000:
            _FOLD_CACHE[ch] = out
    return out


def fold(s: str) -> str:
    """Lower case, accents removed, typographic apostrophes simplified, invisible characters removed.
    One character in, one character out (offsets in the folded text are offsets in the input once
    invisible characters are removed)."""
    s = strip_invisible(s or "")
    if s.isascii():
        return s.lower()
    return "".join(_fold_char(ch) for ch in s)


def ref_key(ref: Any) -> str:
    """Compare form of a reference: upper case, spaces and separators removed."""
    if not isinstance(ref, str):
        return ""
    return re.sub(r"[\s\-_./]", "", strip_invisible(ref)).upper()


_OCR_FOLD = str.maketrans({"O": "0", "I": "1", "L": "1", "|": "1", "!": "1", "S": "5"})


def ocr_ref_key(ref: Any) -> str:
    """``ref_key`` with the usual OCR confusions folded (O/0, I/l/1, S/5)."""
    return ref_key(ref).translate(_OCR_FOLD)


def canonical_ref(ref: str | None, known: Iterable[str] | None, ocr: bool) -> str | None:
    """The known reference ``ref`` stands for: exact (spacing and case ignored) first, then, for an
    OCR'd document only, a unique match after folding O/0, I/1, S/5. ``None`` when none matches."""
    if not ref:
        return None
    refs = [k for k in (known or []) if isinstance(k, str) and k]
    key = ref_key(ref)
    exact = [k for k in refs if ref_key(k) == key]
    if len(set(exact)) == 1:
        return exact[0]
    if ocr:
        okey = ocr_ref_key(ref)
        folded = {k for k in refs if ocr_ref_key(k) == okey}
        if len(folded) == 1:
            return next(iter(folded))
    return None


# ------------------------------------------------------------------------------------------------
# Numbers
# ------------------------------------------------------------------------------------------------

_CUR = r"(?:US\$|CA\$|C\$|A\$|\$|€|£|EUR|USD|GBP|CHF|CAD|AUD|euros?)"
_NUM_CORE = r"\d{1,3}(?:[ \u00a0\u202f.,']\d{3}){1,5}(?:[.,]\d{1,4})?|\d{1,15}(?:[.,]\d{1,4})?"
_AMOUNT_RE = re.compile(
    rf"(?<![\w./\-])(?:\(\s?)?(?:[-\u2212]\s?)?(?:{_CUR}\s?)?(?:[-\u2212]\s?)?(?:{_NUM_CORE})(?![\d%]|[.,/]\d)"
    rf"(?:\s?{_CUR}(?![A-Za-z]))?(?:\s?\))?(?:\s?[-\u2212](?!\d))?",
    re.IGNORECASE,
)
_RATE_RE = re.compile(r"(?<![\d.,])(\d{1,2}(?:[.,]\d{1,3})?)\s?%")
_DATE_LIKE_RE = re.compile(r"^\d{1,4}[/.\-]\d{1,2}[/.\-]\d{1,4}$")
_HINT_FR_RE = re.compile(r"\d,\d{2}(?![\d])")
_HINT_EN_RE = re.compile(r"\d\.\d{2}(?![\d])")


def number_hint(text: str) -> str | None:
    """"fr" when amounts use a decimal comma, "en" for a decimal point, ``None`` if unclear."""
    fr = len(_HINT_FR_RE.findall(text[:MAX_TEXT]))
    en = len(_HINT_EN_RE.findall(text[:MAX_TEXT]))
    if fr > en:
        return "fr"
    if en > fr:
        return "en"
    return None


def _amount(tok: str, hint: str | None) -> Decimal | None:
    v = parse_amount(tok)
    if v is None and hint:
        v = parse_amount(tok, hint)
    return v


def _candidates(tok: str, hint: str | None) -> list[Decimal]:
    """Every reading of a printed quantity or price (no hint, document hint, the other one)."""
    out: list[Decimal] = []
    for h in (None, hint, "fr", "en"):
        v = parse_price(tok, h)
        if v is not None and v not in out:
            out.append(v)
    return out


def amounts_in(line: str) -> list[str]:
    """Money-looking tokens of a line, in order (percentages, dates and ids excluded)."""
    return [m.group(0).strip() for m in _AMOUNT_RE.finditer(line[:2000])]


def _rate(line: str) -> Decimal | None:
    m = _RATE_RE.search(line[:2000])
    if not m:
        return None
    try:
        r = Decimal(m.group(1).replace(",", "."))
    except InvalidOperation:
        return None
    return r if 0 <= r <= 100 else None


# ------------------------------------------------------------------------------------------------
# IBANs
# ------------------------------------------------------------------------------------------------

_IBAN_RE = re.compile(r"(?<![A-Za-z0-9])([A-Z]{2}\d{2}(?:[ \u00a0]?[A-Z0-9]{1,4}){3,9})(?![A-Za-z0-9])")
_IBAN_LENGTHS = {
    "AD": 24, "AE": 23, "AT": 20, "BA": 20, "BE": 16, "BG": 22, "BH": 22, "CH": 21, "CY": 28, "CZ": 24,
    "DE": 22, "DK": 18, "EE": 20, "ES": 24, "FI": 18, "FO": 18, "FR": 27, "GB": 22, "GI": 23, "GL": 18,
    "GR": 27, "HR": 21, "HU": 28, "IE": 22, "IL": 23, "IS": 26, "IT": 27, "KW": 30, "LB": 28, "LI": 21,
    "LT": 20, "LU": 20, "LV": 21, "MA": 28, "MC": 27, "ME": 22, "MK": 19, "MT": 31, "MU": 30, "NL": 18,
    "NO": 15, "PL": 28, "PT": 25, "QA": 29, "RO": 24, "RS": 22, "SA": 24, "SE": 24, "SI": 19, "SK": 24,
    "SM": 27, "TN": 24, "TR": 26, "UA": 29,
}


def iban_valid(iban: str) -> bool:
    s = re.sub(r"\s", "", iban or "").upper()
    if not re.fullmatch(r"[A-Z]{2}\d{2}[A-Z0-9]{10,30}", s):
        return False
    expected = _IBAN_LENGTHS.get(s[:2])
    if expected is not None and len(s) != expected:
        return False
    moved = s[4:] + s[:4]
    digits = "".join(str(int(c, 36)) for c in moved)
    return int(digits) % 97 == 1


def find_ibans(text: str) -> tuple[list[str], int]:
    """(valid IBANs without spaces, in order, unique; count of IBAN-shaped tokens failing mod-97)."""
    out: list[str] = []
    bad = 0
    t = strip_invisible(text or "")[:MAX_TEXT].upper()
    for m in _IBAN_RE.finditer(t):
        raw = re.sub(r"\s", "", m.group(1))
        expected = _IBAN_LENGTHS.get(raw[:2])
        cand = raw[:expected] if expected and len(raw) > expected else raw
        if iban_valid(cand):
            if cand not in out:
                out.append(cand)
        elif expected and len(raw) >= expected - 2 and len(raw) >= 14:
            bad += 1
    return out, bad


# ------------------------------------------------------------------------------------------------
# Labels
# ------------------------------------------------------------------------------------------------

_TOKEN = r"([A-Za-z0-9][A-Za-z0-9\-/_.]{1,40})"
_NUMLBL = r"(?:n\s?[°º]|no\b\.?|nr\b\.?|num(?:ero|ber)?\b\.?|#|ref(?:erence)?\b\.?|id\b)"
_INV_WORD = r"(?:facture|invoice|avoir|credit\s?note|note\s+de\s+credit|credit\s+memo|bill|factura|rechnung)"
_INV_RE_A = re.compile(rf"\b({_INV_WORD})[ \t]{{0,3}}(?:{_NUMLBL}[ \t]{{0,3}})?[:#]?[ \t]{{0,3}}{_TOKEN}")
_INV_RE_B = re.compile(rf"(?:{_NUMLBL}|numero)[ \t]{{0,3}}(?:de\s+(?:la\s+|l')?|d')?({_INV_WORD})[ \t]{{0,3}}[:#]?[ \t]{{0,3}}{_TOKEN}")
_INV_REF_BEFORE = re.compile(r"(?:\bsur|\bon|\bagainst|\bre|\bfor|\bto|\bpour|\bde\s+la|\bof|\bsuite\s+a\s+la|\bvotre|\byour)\s+$")
_DATE_BEFORE = re.compile(r"(?:\bdate\s+(?:de\s+(?:la\s+)?|d')?|\bdated?\s*)$")

_PO_LABEL = (r"(?:bon\s+de\s+commande|purchase\s+order|order\s+(?:reference|ref\b\.?|number|no\b\.?|#)|"
             r"your\s+order|votre\s+commande|notre\s+commande|ref(?:erence)?\s+(?:de\s+)?commande|"
             r"commande|p\.?\s?o\b\.?|order)")
_PO_RE = re.compile(rf"\b{_PO_LABEL}[ \t]{{0,3}}(?:{_NUMLBL}[ \t]{{0,3}})?[:#]?[ \t]{{0,3}}{_TOKEN}")

_VAT_RE = re.compile(
    r"(?<![A-Za-z0-9])(FR\s?[0-9A-Z]{2}\s?\d{3}\s?\d{3}\s?\d{3}|GB\s?\d{3}\s?\d{4}\s?\d{2}(?:\s?\d{3})?|"
    r"(?:DE|IT|ES|BE|NL|LU|PT|AT|IE|DK|FI|SE|PL|CZ|SK|HU|RO|BG|HR|SI|EE|LV|LT|GR|EL|CY|MT|CHE)[\s\-]?(?=[0-9A-Z]{0,3}\d{6})[0-9A-Z]{8,12}|"
    r"US-EIN-\d{2}-\d{7}|(?<=EIN)[:\s]{1,3}\d{2}-\d{7})(?![A-Za-z0-9])"
)
_CLIENT_LINE = re.compile(r"\b(?:client|destinataire|customer|bill\s+to|ship\s+to|facture\s+a|adresse\s+de\s+facturation|"
                          r"invoice\s+address|billing\s+address|livre\s+a|sold\s+to|acheteur|buyer)\b")

# Due date first (a due label also contains date words).
_DUE_LBL = re.compile(
    r"\b(?:date\s+d'?\s?echeance|date\s+limite(?:\s+de\s+(?:paiement|reglement))?|echeance|"
    r"a\s+regler\s+(?:avant\s+le|avant|le|au\s+plus\s+tard\s+le|au\s+plus\s+tard)|a\s+payer\s+avant(?:\s+le)?|"
    r"payable\s+(?:avant\s+le|avant|le|by|before|on|until)|paiement\s+(?:avant\s+le|avant|le)|"
    r"payment\s+due(?:\s+date)?(?:\s+on|\s+by)?|due\s+date|due\s+(?:by|on)|to\s+be\s+paid\s+(?:by|before|on)|"
    r"pay\s+(?:by|before)|date\s+of\s+payment|payment\s+date|due)\b"
)
_ISSUE_LBL = re.compile(
    r"\b(?:date\s+de\s+(?:la\s+)?facture|date\s+de\s+l'avoir|date\s+d'?\s?emission|date\s+de\s+facturation|"
    r"invoice\s+date|credit\s+note\s+date|date\s+of\s+issue|issue\s+date|issued\s+on|issued|emise\s+le|"
    r"dated|date|du)\b"
)

_TOTAL_STRONG = re.compile(
    r"\b(?:total\s+t\.?t\.?c\.?|montant\s+t\.?t\.?c\.?|net\s+a\s+payer|total\s+a\s+payer|reste\s+a\s+payer|"
    r"amount\s+due|total\s+due|balance\s+due|grand\s+total|total\s+amount\s+due|total\s+to\s+pay|"
    r"total\s+\(?incl|total\s+tvac|invoice\s+total|total\s+amount|amount\s+payable|a\s+payer)\b"
)
_UNTAXED = re.compile(
    r"\b(?:sous[\s\-]?total|total\s+h\.?\s?t\b\.?|montant\s+h\.?\s?t\b\.?|total\s+hors\s+tax\w*|montant\s+hors\s+tax\w*|"
    r"net\s+amount|sub[\s\-]?total|total\s+excl\w*|total\s+net\b|net\s+total|total\s+before\s+tax|"
    r"amount\s+before\s+tax|untaxed(?:\s+amount)?|base\s+h\.?\s?t|net\s+h\.?\s?t|total\s+\(?excl\w*|taxable\s+amount)"
)
_TAX = re.compile(
    r"\b(?:total\s+t\.?v\.?a\.?|total\s+vat|total\s+tax(?:es)?|montant\s+t\.?v\.?a\.?|t\.?v\.?a\.?|vat|"
    r"sales\s+tax|tax(?:es)?|gst|hst)\b"
)
_TAX_TOTAL = re.compile(r"\b(?:total\s+t\.?v\.?a|total\s+vat|total\s+tax|montant\s+total\s+(?:de\s+la\s+)?tva)")
_TAX_ID = re.compile(
    r"(?:tax\s+id|tax\s+number|vat\s*(?:/\s*)?(?:id|no\b|number|reg)|n[°o.]?\s*(?:de\s+)?tva|tva\s+intra|"
    r"numero\s+(?:de\s+)?tva|tva\s+fournisseur|tva\s*:?\s*[a-z]{2}\s?\d|vat\s*:?\s*[a-z]{2}\s?\d|identifi|siret|siren|ein\b)"
)
_TOTAL_PLAIN = re.compile(r"\b(?:total|montant\s+total|amount|somme)\b")

_DOC_CREDIT = re.compile(r"\b(?:credit\s?note|note\s+de\s+credit|credit\s+memo|facture\s+d'avoir|gutschrift)\b|"
                         r"(?:^|\n)\s{0,10}avoir\b|\bavoir\s{0,3}(?:n\s?[°º]|no\b\.?|#|:)?\s{0,3}[a-z]{0,6}[\-/]?\d")
_DOC_INVOICE = re.compile(r"\b(?:facture|invoice|bill|factura|rechnung|note\s+de\s+frais)\b")
_DOC_NOT_BILL = re.compile(
    r"(?:^|\n)\s{0,10}(?:devis|quotation|quote|pro\s?-?\s?forma(?:\s+invoice)?|facture\s+pro\s?-?\s?forma|"
    r"bon\s+de\s+livraison|delivery\s+note|packing\s+list|releve\s+de\s+compte|statement\s+of\s+account|"
    r"account\s+statement)[ \t]{0,3}(?:n\s?[\u00b0\u00ba]|no\b|#|:|\d|$|\n)"
)
_REMINDER = re.compile(r"\b(?:relance|rappel|reminder|overdue|impayee?s?|unpaid|past\s+due|outstanding|en\s+retard|"
                       r"second\s+notice|final\s+notice|mise\s+en\s+demeure)\b")

_ROW_NOT_ITEM = re.compile(
    r"^(?:sous[\s\-]?total|total|montant\s+(?:ht|ttc|tva|total)|net\s+(?:a\s+payer|amount|total)|t\.?v\.?a|vat|tax|"
    r"amount\s+due|balance|sub[\s\-]?total|grand\s+total|remise|discount|acompte|deposit|frais\s+de\s+port|"
    r"shipping|iban|bic|swift|date|echeance|due|page|client|destinataire|customer|facture|invoice|avoir|"
    r"commande|order|ref|reference|n\s?[°º]|siret|siren|capital|rcs|tel|phone|fax|email|e-mail|www|http)\b"
)

# Header words of item tables.
_H_DESC = re.compile(r"\b(?:designation|description|article|item|produit|product|libelle|prestation|service|details?|"
                     r"intitule|objet|goods)\b")
_H_QTY = re.compile(r"\b(?:qte|qty|quantite|quantity|quant|nb|nbre|nombre|units?|unites|qt|pcs|pieces)\b")
_H_PRICE = re.compile(r"\b(?:p\.?\s?u\.?(?:\s?h\.?t\.?)?|prix\s+unitaire|prix\s+u|prix|unit\s+price|price|rate|tarif|"
                      r"unit\s+cost|cout\s+unitaire|pu\s?ht)\b")
_H_TOTAL = re.compile(r"\b(?:total|montant|amount|line\s+total|sum|net)\b")
_H_TAX = re.compile(r"\b(?:tva|vat|tax|taux)\b")
_H_REF = re.compile(r"\b(?:ref|reference|code|sku|art\.?\s?no)\b")

# Labelled item blocks.
_L_QTY = re.compile(r"\b(?:quantite|quantity|qte|qty|nombre|qt)\b\s{0,3}[:=]?\s{0,3}(?P<v>[-\u2212]?\d[\d\s.,']{0,20}?)(?=\s|$|[a-z])")
_L_PRICE = re.compile(
    rf"\b(?:prix\s+unitaire(?:\s+h\.?t\.?)?|p\.?u\.?(?:\s?h\.?t\.?)?|unit\s+price|unit\s+cost|price\s+per\s+unit|"
    rf"rate|price|prix)\b\s{{0,3}}[:=]?\s{{0,3}}(?P<v>(?:{_CUR}\s?)?[-\u2212]?\d[\d.,']{{0,20}}(?:\s?{_CUR})?)"
)
_L_TOTAL = re.compile(
    rf"\b(?:line\s+total|montant(?:\s+h\.?t\.?)?|total(?:\s+h\.?t\.?)?|amount|sous-total)\b\s{{0,3}}[:=]?\s{{0,3}}"
    rf"(?P<v>(?:{_CUR}\s?)?[-\u2212]?\d[\d\s.,']{{0,20}}\d(?:\s?{_CUR})?|(?:{_CUR}\s?)?\d(?:\s?{_CUR})?)"
)
_L_RATE = re.compile(r"\b(?:tva|vat|tax|taux)\b[^%\n]{0,12}?(\d{1,2}(?:[.,]\d{1,3})?)\s?%")
_NUMBERING = re.compile(r"^\s{0,6}(?:\(?\d{1,3}[.)]|[-*\u2022\u2013])\s{1,6}")
_INLINE_X = re.compile(
    rf"^(?P<d>[^\d\n]{{2,120}}?)[\s:\-\u2013]{{1,6}}(?P<q>\d{{1,6}}(?:[.,]\d{{1,3}})?)\s?(?:x|\u00d7|\*)\s?"
    rf"(?P<p>(?:{_CUR}\s?)?\d[\d.,' ]{{0,15}}?(?:\s?{_CUR})?)(?:\s{{0,3}}(?:=|:)\s{{0,3}}(?P<t>(?:{_CUR}\s?)?[-\u2212]?\d[\d.,' ]{{0,18}}(?:\s?{_CUR})?))?\s*$",
    re.IGNORECASE,
)


_NUM_TOK = r"[-\u2212]?\d[\d.,']{0,15}"
_TRAIL_ROW = re.compile(
    rf"^(?P<d>[^\n]{{2,120}}?[A-Za-z\u00c0-\u017f][^\d\n]{{0,40}}?)\s+(?P<q>{_NUM_TOK})\s+(?:{_CUR}\s?)?(?P<p>{_NUM_TOK})"
    rf"(?:\s?{_CUR})?\s+(?:{_CUR}\s?)?(?P<t>{_NUM_TOK})(?:\s?{_CUR})?\s*$",
    re.IGNORECASE,
)


# ------------------------------------------------------------------------------------------------
# Parsed document
# ------------------------------------------------------------------------------------------------


@dataclass
class Parsed:
    """What one document says (internal)."""

    source: str
    text: str
    hint: str | None = None
    invoice_number: str | None = None
    invoice_label: str | None = None
    po: str | None = None
    invoice_date_raw: str | None = None
    due_date_raw: str | None = None
    lines: list[Line] = field(default_factory=list)
    untaxed: Decimal | None = None
    tax: Decimal | None = None
    total: Decimal | None = None
    tax_rate: Decimal | None = None
    currency: str | None = None
    ibans: list[str] = field(default_factory=list)
    vat: str | None = None
    first_line: str | None = None
    credit_kw: bool = False
    invoice_kw: bool = False
    not_bill_kw: bool = False
    reminder_kw: bool = False

    @property
    def structured(self) -> bool:
        """Looks like an invoice body: printed totals or item lines."""
        return self.total is not None or self.untaxed is not None or len(self.lines) > 0

    def score(self) -> int:
        return (3 if self.total is not None else 0) + (2 if self.lines else 0) + (2 if self.invoice_number else 0) + \
            (1 if (self.invoice_kw or self.credit_kw) else 0) + (1 if self.untaxed is not None else 0)


def _lines_of(text: str) -> list[str]:
    return text[:MAX_TEXT].replace("\r\n", "\n").replace("\r", "\n").split("\n")[:MAX_LINES]


def _clean_token(tok: str) -> str:
    return tok.rstrip(".,;:/-_").strip()


def _is_date_token(tok: str) -> bool:
    return bool(_DATE_LIKE_RE.match(tok))


def _vat_shape(tok: str) -> bool:
    if re.search(r"[\-/._]", tok) and not tok.upper().startswith("US-EIN"):
        return False  # VAT numbers are printed without separators (spaces aside)
    t = ref_key(tok)
    return bool(re.fullmatch(r"(?:FR[0-9A-Z]{2}\d{9}|GB\d{9}(?:\d{3})?|[A-Z]{2}\d{8,12}|USEIN\d{9})", t))


def _good_ref(tok: str) -> bool:
    t = _clean_token(tok)
    return (len(t) >= 3 and any(c.isdigit() for c in t) and not _is_date_token(t) and not _vat_shape(t)
            and not iban_valid(t) and not re.fullmatch(r"\d{1,2}[.,]\d{1,2}", t))


def _invoice_number(text: str, folded: str, credit: bool, po: str | None) -> tuple[str | None, str | None]:
    """(number, label word). Title-like candidates first; a number referenced by a credit note
    ("avoir sur facture X") is skipped."""
    cands: list[tuple[int, int, str, str]] = []
    for rx in (_INV_RE_A, _INV_RE_B):
        for m in rx.finditer(folded):
            label = m.group(1)
            tok = text[m.start(2):m.end(2)] if len(text) == len(folded) else m.group(2)
            tok = _clean_token(tok)
            if not _good_ref(tok):
                continue
            if po and ref_key(tok) == ref_key(po):
                continue
            before = folded[max(0, m.start() - 25):m.start()]
            if _DATE_BEFORE.search(before):
                continue
            rank = 0
            if _INV_REF_BEFORE.search(before):
                rank += 2  # a reference to another document ("sur facture X", "for invoice X")
            is_credit_label = label.startswith(("avoir", "credit", "note"))
            if credit and not is_credit_label:
                rank += 1
            line_start = folded.rfind("\n", 0, m.start()) + 1
            if folded[line_start:m.start()].strip() == "":
                rank -= 1  # the label starts its line: a title
            cands.append((rank, m.start(), tok, label))
    if not cands:
        return None, None
    cands.sort(key=lambda c: (c[0], c[1]))
    return cands[0][2], cands[0][3]


def _po_ref(text: str, folded: str, known: list[str], ocr: bool) -> str | None:
    labelled: list[str] = []
    for m in _PO_RE.finditer(folded):
        tok = _clean_token(text[m.start(1):m.end(1)] if len(text) == len(folded) else m.group(1))
        if _good_ref(tok):
            labelled.append(tok)
    if known:
        for tok in labelled:
            c = canonical_ref(tok, known, ocr)
            if c:
                return c
        # A known reference printed without a label.
        for k in known:
            kk = ref_key(k)
            if len(kk) >= 4 and re.search(rf"(?<![A-Za-z0-9]){re.escape(k)}(?![A-Za-z0-9])", text, re.IGNORECASE):
                return k
        if ocr:
            for tok in re.findall(r"(?<![A-Za-z0-9])[A-Za-z0-9][A-Za-z0-9\-]{3,30}(?![A-Za-z0-9])", text):
                if any(c.isdigit() for c in tok):
                    c = canonical_ref(tok, known, True)
                    if c:
                        return c
    return labelled[0] if labelled else None


def _date_after(folded: str, start: int, country: str | None) -> tuple[str | None, int]:
    seg = folded[start:start + 45]
    seg_stripped = re.sub(r"^[\s:.,\-]{0,6}(?:le\s|the\s|on\s)?\s{0,3}", "", seg)
    # The date must start right after the label ("Date de livraison : ..." is not an issue date).
    if not re.match(r"\d|[a-z]{3,9}\.?\s{1,3}\d", seg_stripped):
        return None, start
    d = parse_date(seg_stripped[:32], country)
    if d is None:
        return None, start
    raw_m = re.match(r"[\w/.\-, ]{1,32}", seg_stripped)
    raw = raw_m.group(0).strip(" ,.") if raw_m else seg_stripped[:20]
    return raw, start + len(seg)


def _dates(folded_lines: list[str], skip: set[int], country: str | None) -> tuple[str | None, str | None]:
    issue = due = None
    for i, line in enumerate(folded_lines):
        if i in skip:
            continue
        rest = line
        if due is None:
            for m in _DUE_LBL.finditer(line):
                raw, _ = _date_after(line, m.end(), country)
                if raw:
                    due = raw
                    rest = line[:m.start()] + " " * (len(line) - m.start())
                    break
        if issue is None:
            for m in _ISSUE_LBL.finditer(rest):
                # "date" inside "due date" / "date d'echeance" was consumed above.
                raw, _ = _date_after(rest, m.end(), country)
                if raw:
                    issue = raw
                    break
        if issue and due:
            break
    return issue, due


_ANY_DATE_RE = re.compile(r"(?<!\d)(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{4}|\d{2})(?!\d)")


def infer_country(text: str, currency: str | None, english: bool) -> str | None:
    """Day/month order of numeric dates when the vendor is unknown: an impossible day (13+) on the page
    decides; otherwise US for an English USD document, else day first (``None``)."""
    day_first = month_first = False
    for m in _ANY_DATE_RE.finditer(text[:MAX_TEXT]):
        a, b = int(m.group(1)), int(m.group(2))
        if a > 12 >= b:
            day_first = True
        elif b > 12 >= a:
            month_first = True
    if day_first and not month_first:
        return "FR"
    if month_first and not day_first:
        return "US"
    if english and currency == "USD":
        return "US"
    return None


# ------------------------------------------------------------------------------------------------
# Item lines
# ------------------------------------------------------------------------------------------------

def _split_cells(line: str) -> list[str]:
    if "|" in line:
        cells = line.split("|")
    elif ";" in line:
        cells = line.split(";")
    elif "\t" in line:
        cells = line.split("\t")
    else:
        cells = re.split(r" {2,}|\u00a0{2,}", line)
    return [c.strip() for c in cells if c.strip()]


def _header_roles(cells: list[str]) -> list[str] | None:
    roles: list[str] = []
    hits = 0
    for c in cells:
        f = fold(c)
        if any(ch.isdigit() for ch in f) and not re.search(r"\b(?:pu|p\.u)\b", f):
            return None
        if _H_TAX.search(f) and not _H_TOTAL.search(f):
            roles.append("tax")
        elif _H_PRICE.search(f) and not re.search(r"\btotal\b|\bmontant\b", f):
            roles.append("price")
        elif _H_QTY.search(f):
            roles.append("qty")
        elif _H_TOTAL.search(f):
            roles.append("total")
        elif _H_DESC.search(f):
            roles.append("desc")
        elif _H_REF.search(f):
            roles.append("ref")
        else:
            roles.append("other")
            continue
        hits += 1
    if hits >= 2 and "desc" in roles and ("qty" in roles or "price" in roles):
        return roles
    return None


def _is_numeric_cell(c: str) -> bool:
    s = re.sub(_CUR, "", c, flags=re.IGNORECASE).strip()
    return bool(s) and bool(re.fullmatch(r"\(?[-\u2212]?\s?\d[\d\s.,'\u00a0\u202f]{0,24}\)?[-\u2212]?", s))


def _desc_ok(desc: str) -> bool:
    f = fold(desc)
    if sum(ch.isalpha() for ch in f) < 2:
        return False
    return not _ROW_NOT_ITEM.match(f.strip())


def _pick_line(desc: str, q_tok: str, p_tok: str, t_tok: str | None, hint: str | None,
               rate: Decimal | None) -> Line | None:
    qs = _candidates(q_tok, hint)
    ps = _candidates(p_tok, hint)
    if not qs or not ps:
        return None
    total = _amount(t_tok, hint) if t_tok else None
    if total is not None:
        for q in qs:
            for p in ps:
                try:
                    if abs(money.line_amount(q, p)) == abs(money.round2(total)):
                        return Line(desc, q, p, rate, total)
                except (TypeError, ValueError):
                    continue
    return Line(desc, qs[0], ps[0], rate, total)


def _row_line(cells: list[str], roles: list[str] | None, hint: str | None) -> Line | None:
    if roles is not None and len(cells) == len(roles):
        get = {r: cells[i] for i, r in enumerate(roles) if r not in get_skip}
        desc = get.get("desc")
        if not desc or "qty" not in get or "price" not in get:
            return None
        if not _desc_ok(desc) or not _is_numeric_cell(get["qty"]) or not _is_numeric_cell(get["price"]):
            return None
        rate = _rate(get["tax"]) if "tax" in get else None
        if rate is None and "tax" in get and _is_numeric_cell(get["tax"]):
            try:
                rate = Decimal(re.sub(r"[^\d.,]", "", get["tax"]).replace(",", "."))
            except InvalidOperation:
                rate = None
        total = get.get("total")
        if total is not None and not _is_numeric_cell(total):
            total = None
        return _pick_line(desc.strip(), get["qty"], get["price"], total, hint, rate)
    # No header: description is the first cell with letters, numbers come after it.
    desc_i = next((i for i, c in enumerate(cells) if sum(ch.isalpha() for ch in c) >= 2 and not _is_numeric_cell(c)), None)
    if desc_i is None or not _desc_ok(cells[desc_i]):
        return None
    rate = None
    nums: list[str] = []
    for c in cells[desc_i + 1:]:
        if "%" in c:
            rate = _rate(c)
            continue
        if _is_numeric_cell(c):
            nums.append(c)
    if len(nums) < 2:
        return None
    if len(nums) == 2:
        return _pick_line(cells[desc_i], nums[0], nums[1], None, hint, rate)
    # Find qty x price == total among the numbers (total last when possible).
    for k in range(len(nums) - 1, 1, -1):
        for i in range(0, k):
            for j in range(i + 1, k):
                line = _pick_line(cells[desc_i], nums[i], nums[j], nums[k], hint, rate)
                if line and line.line_total is not None and money.round2(line.line_total) == \
                        abs(money.line_amount(line.qty, line.unit_price)) * (1 if line.line_total >= 0 else -1):
                    return line
    return _pick_line(cells[desc_i], nums[0], nums[1], nums[-1], hint, rate)


get_skip = ("other", "ref")


_CUR_AMOUNT_RE = re.compile(rf"\d[.,]\d{{2}}\s?{_CUR}|{_CUR}\s?\d", re.IGNORECASE)


def _block_value(m: re.Match[str] | None) -> str | None:
    return m.group("v").strip() if m else None


def _items(lines: list[str], folded: list[str], hint: str | None) -> tuple[list[Line], set[int]]:
    """Item lines and the indexes of the text lines they used."""
    items: list[Line] = []
    used: set[int] = set()
    roles: list[str] | None = None
    last_text: tuple[int, str] | None = None
    for i, (line, f) in enumerate(zip(lines, folded)):
        if len(items) >= MAX_ITEM_LINES:
            break
        if not line.strip():
            continue
        # 1. Labelled block: "Quantity: 3 Unit price: 6.175 Line total: $18.53".
        q = _L_QTY.search(f)
        p = _L_PRICE.search(f)
        if q and p:
            t = _L_TOTAL.search(f, p.end())
            desc = None
            head = line[:min(q.start(), p.start())].strip(" :-\u2013")
            if sum(ch.isalpha() for ch in head) >= 2:
                desc = _NUMBERING.sub("", head).strip()
            elif last_text is not None and i - last_text[0] <= 3:
                desc = last_text[1]
                used.add(last_text[0])
            rm = _L_RATE.search(f)
            rate = Decimal(rm.group(1).replace(",", ".")) if rm else None
            if desc and _desc_ok(desc):
                ln = _pick_line(desc, _block_value(q) or "", _block_value(p) or "", _block_value(t), hint, rate)
                if ln is not None:
                    items.append(ln)
                    used.add(i)
                    last_text = None
                    continue
        cells = _split_cells(line)
        # 2. Header row of a table.
        if len(cells) >= 2:
            hr = _header_roles(cells)
            if hr is not None:
                roles = hr
                used.add(i)
                last_text = None
                continue
        # 3. Delimited row.
        if len(cells) >= 3:
            ln = _row_line(cells, roles, hint)
            if ln is not None:
                items.append(ln)
                used.add(i)
                last_text = None
                continue
        # 3b. Single-space row (OCR often loses column gaps): "Kitchen / office supplies 10 125.00 1250.00".
        # Kept only when the three trailing numbers check out exactly: quantity x unit price = amount.
        m3 = _TRAIL_ROW.match(line.strip())
        if m3 and _desc_ok(m3.group("d")) and not any(_is_date_token(m3.group(k)) for k in ("q", "p", "t")):
            desc = _NUMBERING.sub("", m3.group("d")).strip(" :-\u2013")
            ln = _pick_line(desc, m3.group("q"), m3.group("p"), m3.group("t"), hint, None) if _desc_ok(desc) else None
            if ln is not None and ln.line_total is not None and \
                    abs(money.line_amount(ln.qty, ln.unit_price)) == abs(money.round2(ln.line_total)):
                items.append(ln)
                used.add(i)
                last_text = None
                continue
        # 4. Inline "Item: 5 x 185.00 = 925.00".
        m = _INLINE_X.match(line.strip())
        if m and _desc_ok(m.group("d")):
            ln = _pick_line(_NUMBERING.sub("", m.group("d")).strip(" :-\u2013"), m.group("q"), m.group("p"),
                            m.group("t"), hint, None)
            if ln is not None:
                items.append(ln)
                used.add(i)
                last_text = None
                continue
        stripped = _NUMBERING.sub("", line).strip()
        if sum(ch.isalpha() for ch in stripped) >= 2 and len(stripped) <= 120 and _desc_ok(stripped) \
                and not _CUR_AMOUNT_RE.search(stripped):
            last_text = (i, stripped)
        elif stripped:
            last_text = None
    return items, used


# ------------------------------------------------------------------------------------------------
# Totals
# ------------------------------------------------------------------------------------------------

def _value_on(lines: list[str], i: int, label_end: int, hint: str | None) -> Decimal | None:
    toks = amounts_in(lines[i][label_end:])
    if toks:
        return _amount(toks[-1], hint)
    # "Total TTC" alone on its line, the amount on the next one.
    if len(lines[i].strip()) <= 40:
        for j in range(i + 1, min(i + 3, len(lines))):
            nxt = lines[j].strip()
            if not nxt:
                continue
            toks = amounts_in(nxt)
            if toks and len(re.sub(r"[\d\s.,€$£\-]|EUR|USD|GBP", "", nxt, flags=re.IGNORECASE)) <= 3:
                return _amount(toks[-1], hint)
            break
    return None


def _totals(lines: list[str], folded: list[str], used: set[int], hint: str | None) -> dict[str, Any]:
    untaxed: Decimal | None = None
    total_strong: Decimal | None = None
    total_plain: Decimal | None = None
    tax_rows: list[tuple[Decimal | None, Decimal, bool]] = []
    for i, f in enumerate(folded):
        if i in used or not f.strip():
            continue
        m = _TOTAL_STRONG.search(f)
        if m:
            v = _value_on(lines, i, m.end(), hint)
            if v is not None and total_strong is None:
                total_strong = v
            continue
        m = _UNTAXED.search(f)
        if m:
            v = _value_on(lines, i, m.end(), hint)
            if v is not None and untaxed is None:
                untaxed = v
            continue
        m = _TAX.search(f)
        if m and not _TAX_ID.search(f) and not _VAT_RE.search(lines[i].upper()):
            v = _value_on(lines, i, m.end(), hint)
            if v is not None:
                tax_rows.append((_rate(lines[i]), v, bool(_TAX_TOTAL.search(f))))
            continue
        m = _TOTAL_PLAIN.search(f)
        if m and not _TAX_ID.search(f):
            v = _value_on(lines, i, m.end(), hint)
            if v is not None:
                total_plain = v  # the last plain "Total" of the page
    tax: Decimal | None = None
    rates: set[Decimal] = set()
    if tax_rows:
        totals_rows = [r for r in tax_rows if r[2]]
        if totals_rows:
            tax = totals_rows[0][1]
        else:
            tax = sum((r[1] for r in tax_rows), Decimal(0))
        rates = {r[0] for r in tax_rows if r[0] is not None}
    return {
        "untaxed": untaxed,
        "tax": tax,
        "total": total_strong if total_strong is not None else total_plain,
        "tax_rate": next(iter(rates)) if len(rates) == 1 else None,
    }


# ------------------------------------------------------------------------------------------------
# One document
# ------------------------------------------------------------------------------------------------

def _title_zone(folded: str) -> str:
    return "\n".join(folded.split("\n")[:25])


def parse_document(source: str, text: str, known_po_refs: Iterable[str] | None = None,
                   country: str | None = None, ocr: bool = False) -> Parsed:
    text = strip_invisible(text or "")[:MAX_TEXT]
    folded_full = fold(text)
    if len(folded_full) != len(text):  # rare: folding changed the length; offsets only from folded
        text_for_tokens = folded_full
    else:
        text_for_tokens = text
    p = Parsed(source=source, text=text)
    p.hint = number_hint(text)
    lines = _lines_of(text)
    folded = _lines_of(folded_full)
    if len(folded) != len(lines):
        folded = [fold(l) for l in lines]
    title = _title_zone(folded_full)
    p.credit_kw = bool(_DOC_CREDIT.search(title))
    p.invoice_kw = bool(_DOC_INVOICE.search(folded_full))
    p.not_bill_kw = bool(_DOC_NOT_BILL.search(title)) and not re.search(r"(?:^|\n)\s{0,10}(?:facture|invoice)\b(?!\s+pro)", title)
    p.reminder_kw = bool(_REMINDER.search(folded_full))
    known = [k for k in (known_po_refs or []) if isinstance(k, str)]
    p.po = _po_ref(text_for_tokens, folded_full, known, ocr)
    p.invoice_number, p.invoice_label = _invoice_number(text_for_tokens, folded_full, p.credit_kw, p.po)
    if p.po and p.invoice_number and ref_key(p.po) == ref_key(p.invoice_number):
        p.po = None
    items, used = _items(lines, folded, p.hint)
    p.lines = items
    tot = _totals(lines, folded, used, p.hint)
    p.untaxed, p.tax, p.total, p.tax_rate = tot["untaxed"], tot["tax"], tot["total"], tot["tax_rate"]
    p.currency = detect_currency(text)
    english = len(re.findall(r"\b(?:invoice|total|due|amount|quantity|price|date)\b", folded_full)) > \
        len(re.findall(r"\b(?:facture|montant|echeance|quantite|prix|regler|du|le)\b", folded_full))
    eff_country = country or infer_country(text, p.currency, english)
    p.invoice_date_raw, p.due_date_raw = _dates(folded, used, eff_country)
    p.ibans, _ = find_ibans(text)
    for i, line in enumerate(lines[:80]):
        if _CLIENT_LINE.search(folded[i]):
            continue
        m = _VAT_RE.search(line.upper())
        if m:
            p.vat = re.sub(r"[\s:]", "", m.group(1))
            break
    p.first_line = _vendor_line(lines)
    if p.first_line:
        p.first_line = p.first_line[:120]
    return p


_GREETING = re.compile(r"^(?:hello|hi|dear|good\s(?:morning|afternoon|evening)|bonjour|bonsoir|madame|monsieur|"
                       r"cher|chere|mesdames|messieurs|salut|kind\sregards|best\sregards|regards|cordialement|"
                       r"bien\sa\svous|sincerely|thanks|thank\syou|merci)\b")
_LEGAL_FORM = re.compile(r"\b(?:sa|sas|sasu|sarl|eurl|snc|sci|scop|ltd|limited|inc|llc|llp|plc|gmbh|ag|bv|nv|spa|srl|"
                         r"sl|sp\.?\s?z\.?\s?o\.?\s?o|corp|corporation|co|company|& cie|et cie)\.?$")


def _vendor_line(lines: list[str]) -> str | None:
    """The line most likely to be the issuer's name: the first one that ends in a legal form (SA,
    SAS, Ltd, GmbH...), else the first plain line. Greetings, sentences, labelled lines ("Bill to:"),
    document titles and the recipient block are skipped, so "Hello," or a signature is never taken."""
    plain: str | None = None
    for raw in lines[:60]:
        s = raw.strip()
        if sum(ch.isalpha() for ch in s) < 3 or len(s) > 80:
            continue
        f = fold(s)
        if _GREETING.match(f) or s.endswith((",", ".", "!", "?", ":")) or ":" in s or "@" in s:
            continue
        if _CLIENT_LINE.search(f) or _DOC_INVOICE.search(f) or _DOC_CREDIT.search(f) or _REMINDER.search(f):
            continue
        if _LEGAL_FORM.search(f):
            return s
        if plain is None:
            plain = s
    return plain


def looks_like_invoice(p: Parsed) -> bool:
    return p.structured and not p.not_bill_kw


# ------------------------------------------------------------------------------------------------
# The email
# ------------------------------------------------------------------------------------------------

def _domain(addr: str) -> str | None:
    if not isinstance(addr, str) or "@" not in addr:
        return None
    return addr.rsplit("@", 1)[1].strip().lower().rstrip(">") or None


def _different(a: Parsed, b: Parsed) -> bool:
    if a.invoice_number and b.invoice_number and ref_key(a.invoice_number) != ref_key(b.invoice_number):
        return True
    if a.total is not None and b.total is not None and abs(a.total) != abs(b.total):
        return True
    return False


def _body_invoice_part(text: str) -> str:
    """The invoice inside a body: after a ``---`` separator when there is one."""
    m = re.search(r"(?m)^\s*-{3,}\s*$", text)
    if m and len(text) - m.end() > 40:
        return text[m.end():]
    return text


def extract_facts(email: Email, docs: list[Document], known_po_refs: Iterable[str] | None = None,
                  country: str | None = None) -> ExtractedDoc:
    """Tier 1 extraction. Never raises (an internal error gives an empty, unvalidated result)."""
    try:
        return _extract(email, docs, list(known_po_refs or []), country)
    except Exception as exc:  # noqa: BLE001 - one odd document must not lose the email
        log.warning("facts extraction failed: %s", type(exc).__name__)
        out = ExtractedDoc(tier="regex", confidence=0.0)
        out.problems.append("tier 1 extraction failed")
        return out


def _extract(email: Email, docs: list[Document], known: list[str], country: str | None) -> ExtractedDoc:
    from . import validate as _validate  # late import: validate imports this module

    out = ExtractedDoc(tier="regex")
    out.vendor_email_domain = _domain(getattr(email, "from_addr", "") or "")
    body_doc = next((d for d in docs if d.source == "body"), None)
    attach = [d for d in docs if d.source != "body"]
    out.unreadable_documents = sum(1 for d in attach if d.error and (d.source.startswith(("pdf:", "image:"))))

    parsed: list[tuple[Document, Parsed]] = []
    for d in attach:
        if d.error and not (d.visible_text or "").strip():
            continue
        if not (d.visible_text or "").strip():
            continue
        parsed.append((d, parse_document(d.source, d.visible_text, known, country, bool(d.ocr_used))))
    body_parsed: Parsed | None = None
    if body_doc is not None and (body_doc.visible_text or "").strip():
        body_parsed = parse_document("body", _body_invoice_part(body_doc.visible_text), known, country, False)

    invoices = [(d, p) for d, p in parsed if looks_like_invoice(p)]
    main: tuple[Document | None, Parsed] | None = None
    if invoices:
        invoices.sort(key=lambda dp: -dp[1].score())
        main = invoices[0]
        for d, p in invoices[1:]:
            if p.total is not None and _different(main[1], p):
                out.multiple_invoices = True
                out.notes.append("two different invoices in one email")
                break
        if body_parsed is not None and looks_like_invoice(body_parsed) and body_parsed.total is not None \
                and _different(main[1], body_parsed):
            out.multiple_invoices = True
            out.notes.append("the invoice in the email body differs from the attached one")
    elif body_parsed is not None and looks_like_invoice(body_parsed) and body_parsed.total is not None:
        main = (body_doc, body_parsed)

    folded_mail = fold(" ".join([getattr(email, "subject", "") or "",
                                 (body_doc.visible_text if body_doc else "") or ""]))
    if main is None:
        # No readable invoice: a bill only when the email announces one and carries an attachment
        # that could not be read (or read without structure); otherwise not a bill.
        announces_credit = bool(_DOC_CREDIT.search(folded_mail))
        announces = bool(_DOC_INVOICE.search(folded_mail)) or announces_credit
        has_doc = any(d.source.startswith(("pdf:", "image:")) for d in attach)
        reminder = bool(_REMINDER.search(folded_mail))
        if announces and has_doc and not (reminder and not parsed and out.unreadable_documents == 0):
            out.doc_type = "credit_note" if announces_credit else "invoice"
            if out.unreadable_documents:
                out.notes.append("an attached document could not be read")
            else:
                out.notes.append("the attached document could not be parsed")
            # Use what the body or subject says, if anything (never validated: review later).
            src = body_parsed
            if src is not None:
                out.invoice_number = src.invoice_number
                out.po = src.po
            if parsed:
                d0, p0 = max(parsed, key=lambda dp: dp[1].score())
                _fill(out, p0, country)
                out.main_source = d0.source
                out.ocr_used = bool(d0.ocr_used)
        else:
            out.doc_type = "other"
            if body_parsed is not None:
                out.ibans = list(body_parsed.ibans)
        out.confidence = CONFIDENCE_INVALID if out.doc_type != "other" else 0.9
        out.problems.append("no invoice document found")
        return out

    mdoc, mp = main
    out.main_source = mdoc.source if mdoc is not None else "body"
    out.ocr_used = bool(getattr(mdoc, "ocr_used", False))
    out.doc_type = "credit_note" if mp.credit_kw else "invoice"
    _fill(out, mp, country)
    if not out.invoice_number and body_parsed is not None and body_parsed is not mp:
        # The number printed only in the email (rare): taken, the validation checks it is printed.
        out.invoice_number = body_parsed.invoice_number
    if not out.po and known and body_doc is not None:
        # The PO named only in the email text ("votre commande PN01009"): kept only when it is a
        # confirmed PO of the vendor (the PO check in policy still applies).
        whole = strip_invisible(body_doc.visible_text or "")[:MAX_TEXT]
        cand = _po_ref(whole, fold(whole), known, False)
        if cand and canonical_ref(cand, known, False):
            out.po = canonical_ref(cand, known, False)
    # IBANs of every readable text (the security check compares all of them).
    for _d, p in parsed + ([(body_doc, body_parsed)] if body_parsed is not None else []):
        for ib in p.ibans:
            if ib not in out.ibans:
                out.ibans.append(ib)
    raw = raw_text_for(email, docs, out)
    ok, problems = _validate.validate(out, raw)
    out.validated = ok
    out.problems = problems
    out.confidence = CONFIDENCE_VALID if ok else CONFIDENCE_INVALID
    return out


def _fill(out: ExtractedDoc, p: Parsed, country: str | None) -> None:
    out.invoice_number = p.invoice_number
    out.po = p.po
    out.invoice_date_raw = p.invoice_date_raw
    out.due_date_raw = p.due_date_raw
    eff = country or infer_country(p.text, p.currency, False if p.hint == "fr" else p.currency == "USD")
    d1 = parse_date(p.invoice_date_raw, eff) if p.invoice_date_raw else None
    d2 = parse_date(p.due_date_raw, eff) if p.due_date_raw else None
    out.invoice_date = d1.isoformat() if isinstance(d1, date) else None
    out.due_date = d2.isoformat() if isinstance(d2, date) else None
    out.currency = p.currency
    out.lines = list(p.lines)
    out.untaxed, out.tax, out.total, out.tax_rate = p.untaxed, p.tax, p.total, p.tax_rate
    out.ibans = list(p.ibans)
    out.vendor_vat = p.vat
    out.vendor_name = p.first_line


def raw_text_for(email: Email, docs: list[Document], extracted: ExtractedDoc) -> str:
    """The local text a result must come from (main document, plus the body when it is the main
    document), used by the anti-hallucination check."""
    main = next((d for d in docs if d.source == extracted.main_source), None)
    if main is None:
        main = next((d for d in docs if d.source == "body"), None)
    return strip_invisible((main.visible_text if main else "") or "")[:MAX_TEXT]
