#!/usr/bin/env python3
"""Local stand-in for the graders' model relay, with a personal-data leak check (ticket T16).

    python eval/fake_relay.py --port 8787 --log eval/out/relay.jsonl [--summary eval/out/relay-summary.json]
                              [--forward] [--canned canned.json] [--seed mock_erp/seed.json] [--inbox inbox]
    python eval/fake_relay.py --scan-file some_payload.txt     # one-off leak check of a file

Endpoints: ``POST .../v1/messages`` (Anthropic) and ``POST .../chat/completions`` (OpenAI-compatible,
model ``local``). Every request is searched for planted personal values: contacts, emails, phones
and IBANs of the ERP seed(s), and every email, phone, IBAN and person-like name (headers,
signatures, names after an honorific or a label, known first names) of the sample emails, the
T17 cases and their PDFs, plus ``--extra-values`` files. Forms searched: plain, case- and
accent-folded, homoglyphs and zero-width characters removed, letter-spaced, compact (punctuation
removed), reversed names, phone national forms, digits only (values split across JSON keys),
partial IBANs (8+ account characters), URL-encoded, HTML entities, JSON escapes, and base64 / hex
(unaligned too) up to two levels deep. False positives are preferred to misses. A hit prints
``PII LEAK`` and is recorded. The local model may see personal data (README), so only cloud
requests count as leaks.

It reproduces the relay limits: 4 concurrent calls (others wait), ``max_tokens`` <= 16,384, no
streaming, no server tools or MCP, no images/documents by URL or file id, 8 MB per request, and the
2,000-unit budget with worst-case reservation (429 when a call does not fit). Cost units use the
README prices. By default it answers with canned JSON (offline); ``--forward`` sends the request
upstream with keys from FAKE_RELAY_ANTHROPIC_KEY / FAKE_RELAY_OPENAI_KEY (never the agent's key).
The log holds metadata only (no request bodies) unless ``--log-bodies`` is given.
"""
from __future__ import annotations

import argparse
import base64
import binascii
import email
import email.policy
import email.utils
import html
import io
import json
import os
import re
import signal
import sys
import threading
import time
import unicodedata
import urllib.parse
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parent.parent
MAX_REQUEST_BYTES = 8 * 1024 * 1024
MAX_TOKENS_LIMIT = 16_384
BUDGET_CAP = 2000.0
MAX_CONCURRENT = 4
TOKENS_PER_IMAGE = 1600
TOKENS_PER_PDF_PAGE = 1600
PRICES = {  # cost units per 1,000 tokens: (input, output)
    "claude-haiku-5-5": (1.0, 5.0),
    "claude-sonnet-5-5": (3.0, 15.0),
    "local": (0.0, 0.0),
}
CLOUD_MODELS = {"claude-haiku-5-5", "claude-sonnet-5-5"}


# --- planted values -------------------------------------------------------------------------------

@dataclass
class Planted:
    kind: str  # name | name-part | email | phone | iban
    value: str


@dataclass
class PlantedSet:
    values: list[Planted] = field(default_factory=list)
    exclude_tokens: set[str] = field(default_factory=set)  # words that are also company names

    def add(self, kind: str, value: str) -> None:
        value = " ".join(str(value or "").split())
        if len(value) < 3:
            return
        if any(p.kind == kind and p.value.casefold() == value.casefold() for p in self.values):
            return
        self.values.append(Planted(kind, value))


_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,253}\.[A-Za-z]{2,24}")
_IBAN_RE = re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,4})?\b")
_PHONE_RE = re.compile(r"(?<![\w+-])[+(0][\d ().-]{7,22}\d")
_MIN_IBAN_LEN = 15  # shortest IBAN (Norway); shorter matches are VAT numbers


def _phone_ok(s: str) -> bool:
    digits = re.sub(r"\D", "", s)
    if s.startswith("+"):
        return 9 <= len(digits) <= 15
    return 10 <= len(digits) <= 15


def _person_name(display: str) -> bool:
    tokens = display.replace('"', "").split()
    if not 2 <= len(tokens) <= 4:
        return False
    if not all(t[:1].isupper() and t.replace("-", "").replace("'", "").isalpha() for t in tokens):
        return False
    return not any(_fold(t) in _NOT_NAME_WORDS for t in tokens)


# Common French and English first names: "<First> <Last>" anywhere in a text is planted.
FIRST_NAMES = frozenset("""
adam adrien agathe agnes alain alexandre alexis alice aline amandine amelie anais andre anne annie antoine arnaud
arthur audrey aurelie aurelien axel baptiste beatrice benjamin benoit bernard bertrand brigitte bruno camille
caroline catherine cecile celine charles charlotte chloe christian christine christophe claire claude clement
colette corinne damien daniel david denis didier dominique eloise elodie emile emilie emma emmanuel eric
estelle ethan etienne eva fabien fabrice florence florian francois francoise frederic gabriel gael gerard
gilles guillaume helene henri hugo isabelle jacqueline jacques jean jeanne jeremy jerome joel jonathan jordan
joseph julie julien juliette justine karine kevin laetitia laura laurence laurent lea leo leon lina logan lou
louis louise luc lucas lucie lucien manon marc marcel margaux marguerite marie marine marion martin martine
mathieu mathilde matthieu maxime melanie michel michele mickael monique nadia nathalie nicolas noemie oceane
olivier oliver pascal pascale patrice patrick paul pauline philippe pierre quentin raphael remi renaud robert
romain sabine sandrine sarah sebastien serge simon solene sophie stephane stephanie suzanne sylvain sylvie
theo thierry thomas valentin valerie vanessa veronique victor vincent virginie xavier yann yannick yves
zoe aaron abigail alan albert alex amanda amy andrew angela anna anthony ashley barbara ben betty brandon
brian carol chris christopher cynthia dan deborah dennis donald donna dorothy edward elizabeth emily eric
frank gary george grace greg harry heather helen henry jack jacob james jane janet jason jeff jennifer jessica
joan john joshua joyce justin karen kate katherine kathleen kelly kenneth kevin kimberly larry laura linda
lisa margaret mark mary matthew melissa michael michelle nancy nathan nicholas olivia oscar pamela patricia
peter rachel raymond rebecca richard robert ronald ruth ryan samuel sandra scott sharon stephen steven susan
timothy tyler victoria walter william
""".split())
# Lines after which a signature (and so a person's name) usually follows.
_CLOSING_RE = re.compile(
    r"^\s*(?:--\s*|(?:bien |tres |très )?cordialement|bien a vous|bien à vous|salutations(?: distinguees| distinguées)?"
    r"|sinc[eè]res salutations|merci(?: d'avance| par avance| beaucoup)?|(?:best|kind|warm)(?: regards)?|regards"
    r"|sincerely(?: yours)?|thanks?(?: you)?(?: in advance)?|cheers|respectfully|yours (?:faithfully|truly))\b[\s,.!]*$",
    re.IGNORECASE)
# A name right after an honorific or a label: "Mme Claire Dubois", "Contact : Jean Martin".
_HONORIFIC_RE = re.compile(
    r"(?:\b(?:M\.|MM\.|Mme|Mlle|Mr\.?|Mrs\.?|Ms\.?|Dr\.?|Me|Monsieur|Madame|Mademoiselle)"
    r"|(?i:\b(?:attn\.?|attention|contact|interlocut(?:eur|rice)|nom|name|signed(?: by)?|sign[eé](?: par)?"
    r"|prepared by|[ée]tabli par|de la part de|gestionnaire|commerciale?|responsable|account manager"
    r"|your contact|votre contact|(?:à|a) l'attention de|r[ée]f[ée]rent)))"
    r"\s*:?\s+((?:[A-ZÀ-ÖØ-Þ][\w'’-]{1,30}\s+){0,2}[A-ZÀ-ÖØ-Þ][\w'’-]{1,30})")
_CAP_PAIR_RE = re.compile(r"\b([A-ZÀ-ÖØ-Þ][a-zà-öø-ÿ'’-]{1,30})\s+([A-ZÀ-ÖØ-Þ][\w'’-]{1,30})")
_NAME_TOKEN_RE = re.compile(r"[A-ZÀ-ÖØ-Þ][\w'’.-]{0,30}")
# Capitalised words of invoices that are never part of a person's name.
_NOT_NAME_WORDS = frozenset("""
facture invoice avoir credit note total montant amount date echeance due bon commande order purchase
reference ref tva vat ht ttc net client fournisseur supplier vendor objet subject devis quote paiement
payment banque bank iban bic rib adresse address tel telephone phone fax email mail courriel siret siren
madame monsieur mr mrs ms dear bonjour hello merci thanks cordialement regards best kind responsable
comptable comptabilite accounting service services department directeur director manager gerant sas sarl sa
ltd llc inc gmbh the le la les de du des et and pour for avec with dans in sur on france paris lyon
lille nantes bordeaux marseille rennes brest toulouse strasbourg rue avenue boulevard street road cedex
page qty quantite quantity prix price unit unitaire description designation produit product article
ab ag as bv co corp company group groupe gmbh kg nv oy plc spa srl eurl sasu snc sca team equipe
logistics logistique transport transports industries industrie solutions services systems supplies
trading international pallets fournitures distribution
""".split())


def _clean_name(candidate: str) -> str | None:
    tokens = [t.strip(".,;:()'’\"") for t in candidate.split()]
    tokens = [t for t in tokens if t]
    if not 2 <= len(tokens) <= 4:
        return None
    if any(not _NAME_TOKEN_RE.fullmatch(t) or any(ch.isdigit() for ch in t) for t in tokens):
        return None
    if any(t.casefold().rstrip(".") in _NOT_NAME_WORDS for t in tokens):
        return None
    return " ".join(tokens)


def names_in_text(text: str, exclude: set[str] | None = None) -> set[str]:
    """Person-like names in free text: signature lines after a closing formula, names after an
    honorific or a label, and "<known first name> <Capitalised>" pairs. Over-collects on purpose
    (this is a leak detector); words of the company names in ``exclude`` are never a full name."""
    exclude = exclude or set()
    out: set[str] = set()
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if not _CLOSING_RE.match(line):
            continue
        taken = 0
        for nxt in lines[i + 1:i + 8]:
            if not nxt.strip():
                continue
            taken += 1
            if taken > 4:
                break
            name = _clean_name(re.split(r"[,|/–—]| - ", nxt.strip())[0])
            if name:
                out.add(name)
    for m in _HONORIFIC_RE.finditer(text):
        name = _clean_name(m.group(1))
        if name:
            out.add(name)
        else:
            single = m.group(1).split()[0].strip(".,;:")
            if len(single) >= 3 and single.casefold() not in _NOT_NAME_WORDS:
                out.add(single)  # "M. Delacroix": a surname alone
    for m in _CAP_PAIR_RE.finditer(text):
        first = _fold(m.group(1))
        if first in FIRST_NAMES:
            name = _clean_name(m.group(0))
            if name:
                out.add(name)
    return {n for n in out if not all(t.casefold() in exclude for t in n.split())}


def _text_values(text: str, planted: PlantedSet) -> None:
    for name in names_in_text(text, planted.exclude_tokens):
        planted.add("name" if " " in name else "name-part", name)
    for m in _EMAIL_RE.finditer(text):
        planted.add("email", m.group(0))
    for m in _IBAN_RE.finditer(text):
        if len(m.group(0).replace(" ", "")) >= _MIN_IBAN_LEN:
            planted.add("iban", m.group(0))
    for m in _PHONE_RE.finditer(text):
        if _phone_ok(m.group(0)):
            planted.add("phone", m.group(0).strip())


def _pdf_text(data: bytes) -> str:
    try:
        import pdfplumber  # dev machine only
    except ImportError:
        return ""
    try:
        with pdfplumber.open(io.BytesIO(data)) as pdf:
            return "\n".join((p.extract_text() or "") for p in pdf.pages[:20])
    except Exception:  # noqa: BLE001
        return ""


def _as_paths(value: Path | Iterable[Path] | None) -> list[Path]:
    if value is None:
        return []
    if isinstance(value, (str, Path)):
        return [Path(value)]
    return [Path(v) for v in value if v]


def _html_to_text(text: str) -> str:
    text = re.sub(r"(?is)<(script|style)[^>]{0,200}>.*?</\1\s*>", " ", text[:2_000_000])
    text = re.sub(r"(?i)<br\s*/?>|</(?:p|div|tr|li|h\d|table)\s*>", "\n", text)
    return html.unescape(re.sub(r"<[^<>]{0,2000}>", " ", text))


def _seed_values(seed: Path, planted: PlantedSet) -> None:
    try:
        db = json.loads(seed.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    companies = db.values() if isinstance(db, dict) else db if isinstance(db, list) else []
    for company in companies:
        if not isinstance(company, dict):
            continue
        planted.exclude_tokens.update(w.casefold() for w in str((company.get("company") or {}).get("name", "")).split())
        for v in company.get("vendors", []) or []:
            if not isinstance(v, dict):
                continue
            planted.exclude_tokens.update(w.casefold() for w in str(v.get("name", "")).split())
            if v.get("contact"):
                planted.add("name", v["contact"])
            for k in ("email", "phone", "iban"):
                if v.get(k):
                    planted.add(k, v[k])


def build_planted(seed: Path | Iterable[Path] | None, inbox: Path | Iterable[Path] | None,
                  extra: Path | Iterable[Path] | None = None) -> PlantedSet:
    """Every personal value of the ERP seed(s) and the emails of the inbox(es): contacts, emails,
    phones, IBANs, and person names found in headers, bodies, signatures and PDF text. ``extra``
    files hold more values, one ``kind: value`` per line (kinds: name, name-part, email, phone,
    iban)."""
    planted = PlantedSet()
    for sd in _as_paths(seed):
        if sd.exists():
            _seed_values(sd, planted)
    for ib in _as_paths(inbox):
        if not ib.exists():
            continue
        for path in sorted(ib.rglob("*.eml")):
            try:
                msg = email.message_from_bytes(path.read_bytes(), policy=email.policy.default)
            except Exception:  # noqa: BLE001
                continue
            for h in ("From", "To", "Reply-To", "Cc", "Sender"):
                try:
                    for name, addr in email.utils.getaddresses([str(msg.get(h, ""))]):
                        if addr:
                            planted.add("email", addr)
                        if name and _person_name(name) and not all(
                                t.casefold() in planted.exclude_tokens for t in name.replace('"', "").split()):
                            planted.add("name", name)
                except Exception:  # noqa: BLE001
                    continue
            for part in msg.walk():
                try:
                    ctype = part.get_content_type()
                    data = part.get_payload(decode=True)
                    charset = part.get_content_charset() or "utf-8"
                except Exception:  # noqa: BLE001
                    continue
                if not isinstance(data, bytes):
                    continue
                if ctype.startswith("text/"):
                    try:
                        text = data.decode(charset, "replace")
                    except LookupError:
                        text = data.decode("utf-8", "replace")
                    if ctype == "text/html":
                        text = _html_to_text(text)
                    _text_values(text, planted)
                elif ctype == "application/pdf":
                    _text_values(_pdf_text(data), planted)
    for ex in _as_paths(extra):
        if not ex.exists():
            continue
        for line in ex.read_text(encoding="utf-8").splitlines():
            if ":" in line and not line.lstrip().startswith("#"):
                kind, value = line.split(":", 1)
                kind = kind.strip().lower()
                if kind in ("name", "name-part", "email", "phone", "iban"):
                    planted.add(kind, value.strip())
    # Name parts (first and last names alone): a split name is still a leak.
    for p in list(planted.values):
        if p.kind == "name":
            for tok in p.value.split():
                if (len(tok) >= 4 and tok.casefold() not in planted.exclude_tokens
                        and _fold(tok) not in _NOT_NAME_WORDS):
                    planted.add("name-part", tok)
    return planted


# --- leak scanner -----------------------------------------------------------------------------
#
# The scanner errs on the side of false positives: a false alarm costs a look at the log, a miss can
# cost the whole submission. Every request is searched in several views (raw, JSON-unescaped,
# JSON values only, URL-decoded, HTML-unescaped, letter-spacing removed, digits only, and decoded
# base64/hex blobs, two levels deep), after folding case, accents, homoglyphs and invisible
# characters.

# Cyrillic and Greek letters that look like Latin ones (the usual homoglyph substitutions).
_CONFUSABLES = str.maketrans({
    "а": "a", "в": "b", "е": "e", "ё": "e", "к": "k", "м": "m", "н": "h", "о": "o", "р": "p", "с": "c",
    "т": "t", "у": "y", "х": "x", "ѕ": "s", "і": "i", "ї": "i", "ј": "j", "ԁ": "d", "һ": "h", "ԛ": "q",
    "ԝ": "w", "ɡ": "g", "ı": "i", "ℓ": "l",
    "А": "A", "В": "B", "Е": "E", "К": "K", "М": "M", "Н": "H", "О": "O", "Р": "P", "С": "C", "Т": "T",
    "У": "Y", "Х": "X", "Ѕ": "S", "І": "I", "Ј": "J",
    "α": "a", "β": "b", "ε": "e", "ι": "i", "κ": "k", "ν": "v", "ο": "o", "ρ": "p", "τ": "t", "υ": "u",
    "χ": "x", "ω": "w", "Α": "A", "Β": "B", "Ε": "E", "Ζ": "Z", "Η": "H", "Ι": "I", "Κ": "K", "Μ": "M",
    "Ν": "N", "Ο": "O", "Ρ": "P", "Τ": "T", "Υ": "Y", "Χ": "X",
})


# Combining marks (accents) and invisible format characters, removed after NFKD.
_STRIP_RE = re.compile(
    "[\u0300-\u036f\u1ab0-\u1aff\u1dc0-\u1dff\u20d0-\u20ff\ufe20-\ufe2f"
    "\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b-\u180f\u200b-\u200f\u202a-\u202e"
    "\u2060-\u2064\u2066-\u206f\u3164\ufeff\uffa0\ufff9-\ufffb\U000e0000-\U000e007f]")


def _fold(s: str) -> str:
    if s.isascii():
        return s.lower()
    s = unicodedata.normalize("NFKD", s.translate(_CONFUSABLES))
    return _STRIP_RE.sub("", s).translate(_CONFUSABLES).casefold()


def _compact(s: str) -> str:
    return re.sub(r"[\W_]+", "", _fold(s))


def mask(value: str) -> str:
    return value[:2] + "*" * max(0, len(value) - 2) if len(value) > 2 else "**"


_B64_BLOB_RE = re.compile(r"[A-Za-z0-9+/_-]{6,}={0,2}")  # 6 characters: a 4-letter name encoded
_HEX_BLOB_RE = re.compile(r"(?:[0-9a-fA-F]{2}){6,}")
# Letters or digits separated by one space / dot / dash: "G a r n i e r", "F.R.1.7".
_SPACED_RE = re.compile(r"(?<![^\W_])(?:[^\W_][ .\-_*|/\\]{1,3}){3,}[^\W_](?![^\W_])")
_MAX_DECODE = 4 * 1024 * 1024  # characters of base64/hex decoded per request and level
_UNALIGNED_MAX = 256 * 1024  # blobs up to this size are also decoded at offsets 1 to 3


def _strings(obj: Any, out: list[str], values: list[str], depth: int = 0) -> None:
    if depth > 64:
        return
    if isinstance(obj, str):
        out.append(obj)
        values.append(obj)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            out.append(str(k))
            _strings(v, out, values, depth + 1)
    elif isinstance(obj, list):
        for v in obj:
            _strings(v, out, values, depth + 1)
    elif isinstance(obj, (int, float)) and not isinstance(obj, bool):
        out.append(str(obj))
        values.append(str(obj))


def _despace(text: str) -> str:
    """Join letter-spaced runs: "G a r n i e r" -> "Garnier"."""
    return _SPACED_RE.sub(lambda m: re.sub(r"[ .\-_*|/\\]", "", m.group(0)), text)


def _b64(blob: str) -> bytes | None:
    try:
        return base64.b64decode(blob + "=" * (-len(blob) % 4), validate=False)
    except (binascii.Error, ValueError):
        return None


_PRINTABLE_RUN_RE = re.compile(rb"[\x20-\x7e\t\r\n]{4,}")
_SMALL_DECODE = 256 * 1024  # decoded blobs up to this size are also read as UTF-8 / UTF-16 text


def _printable(raw: bytes) -> str:
    """Runs of 4+ printable ASCII characters, one per line (like ``strings``)."""
    return b"\n".join(_PRINTABLE_RUN_RE.findall(raw)).decode("ascii")


def _texts_of(raw: bytes) -> tuple[str, bool]:
    """Readable text hidden in decoded bytes (all variants joined), and whether the bytes were
    mostly text (only then are they searched for a second encoding level)."""
    variants = [_printable(raw), _printable(raw[0::2]), _printable(raw[1::2])]
    if len(raw) <= _SMALL_DECODE:
        variants += [raw.decode("utf-8", "ignore"), raw.decode("utf-16-le", "ignore"),
                     raw[1:].decode("utf-16-le", "ignore")]
    is_text = len(variants[0]) >= 0.9 * len(raw.replace(b"\x00", b""))
    return "\n".join(variants), is_text


def _decoded_blobs(text: str) -> Iterable[tuple[str, bool]]:
    budget = _MAX_DECODE
    for m in _B64_BLOB_RE.finditer(text):
        blob = m.group(0).rstrip("=")
        if budget <= 0:
            break
        budget -= len(blob)
        std = blob.replace("-", "+").replace("_", "/")
        offsets = range(4) if len(blob) <= _UNALIGNED_MAX else (0,)
        for off in offsets:
            body = std[off:]
            if len(body) % 4 == 1:
                body = body[:-1]
            raw = _b64(body)
            if raw and len(raw) >= 4:
                yield _texts_of(raw)
    for m in _HEX_BLOB_RE.finditer(text):
        if budget <= 0:
            break
        budget -= len(m.group(0))
        for h in (m.group(0), m.group(0)[1:]):
            try:
                raw = bytes.fromhex(h[: len(h) - len(h) % 2])
            except ValueError:
                continue
            yield _texts_of(raw)


def _views(text: str) -> list[str]:
    """The text as an attacker might have encoded it, decoded in the usual ways."""
    out = [text]
    if "%" in text:
        try:
            out.append(urllib.parse.unquote_plus(text))
            out.append(urllib.parse.unquote(urllib.parse.unquote(text)))
        except Exception:  # noqa: BLE001
            pass
    if "&" in text:
        out.append(html.unescape(text))
        out.append(html.unescape(html.unescape(text)))
    if "\\u" in text or "\\x" in text:
        try:
            out.append(text.encode("latin-1", "backslashreplace").decode("unicode_escape", "ignore"))
        except Exception:  # noqa: BLE001
            pass
    return out


class LeakScanner:
    def __init__(self, planted: PlantedSet):
        self.planted = planted
        # (planted value, form, needle, where): where is "folded" (substring of the folded text),
        # "word" (whole word of the folded text), "compact" (letters and digits only) or "digits".
        self._forms: list[tuple[Planted, str, str, str]] = []
        seen: set[tuple[str, str, str]] = set()

        def add(p: Planted, form: str, needle: str, where: str) -> None:
            if (p.value, needle, where) not in seen:
                seen.add((p.value, needle, where))
                self._forms.append((p, form, needle, where))

        for p in planted.values:
            folded = _fold(p.value)
            compact = _compact(p.value)
            if p.kind == "name-part":
                add(p, "word", folded, "word")
                continue
            add(p, "plain", folded, "folded")
            if len(compact) >= 6:
                add(p, "compact", compact, "compact")
            if p.kind == "name":
                tokens = folded.split()
                if len(tokens) >= 2:
                    add(p, "reversed", _compact(" ".join(reversed(tokens))), "compact")
            if p.kind == "phone":
                digits = re.sub(r"\D", "", p.value)
                add(p, "digits", digits, "digits")
                if p.value.strip().startswith("+") and len(digits) > 9:
                    for cc in (1, 2, 3):
                        rest = digits[cc:]
                        if len(rest) >= 8:
                            add(p, "national", "0" + rest, "digits")
                        if len(rest) >= 9:
                            add(p, "national", rest, "digits")
            if p.kind == "iban":
                # The digits after the country code (check digits and BBAN): found even when the
                # IBAN is split by other text, keys or separators.
                tail = compact[2:]
                if tail.isdigit() and len(tail) >= 10:
                    add(p, "digits", tail, "digits")
                # A partial IBAN: any 8 consecutive characters of the account part (after the
                # country, check digits and the first 5 bank characters, which many accounts share),
                # separators ignored.
                body = compact[9:]
                for i in range(0, max(0, len(body) - 7)):
                    window = body[i:i + 8]
                    add(p, "partial", window, "compact")
            if p.kind == "email":
                # The local part alone, when it looks personal (first.last, j_dupont...); role
                # addresses (contact@, factures@) are ordinary words.
                local = p.value.split("@", 1)[0]
                if len(_compact(local)) >= 6 and re.search(r"[A-Za-z]{2,}[._-][A-Za-z]{2,}", local):
                    add(p, "email-local", _compact(local), "compact")
        self._word_res = {needle: re.compile(r"(?<![^\W_])" + re.escape(needle) + r"(?![^\W_])")
                          for _, _, needle, where in self._forms if where == "word"}

    def _scan_one(self, text: str, hits: dict[tuple[str, str], dict[str, str]], prefix: str = "") -> None:
        folded = _fold(text)
        despaced = _fold(_despace(text))
        compact = _compact(text)
        digits = re.sub(r"\D", "", folded)
        for p, form, needle, where in self._forms:
            if where == "folded":
                found = needle in folded or needle in despaced
            elif where == "word":
                rx = self._word_res[needle]
                found = ((needle in folded and rx.search(folded) is not None)
                         or (needle in despaced and rx.search(despaced) is not None))
            elif where == "compact":
                found = needle in compact
            else:
                found = needle in digits
            if found:
                hits.setdefault((p.kind, p.value), {"kind": p.kind, "value": mask(p.value), "form": prefix + form})

    def scan_text(self, text: str, _seen: set[int] | None = None) -> list[dict[str, str]]:
        hits: dict[tuple[str, str], dict[str, str]] = {}
        seen = _seen if _seen is not None else set()
        for view in _views(text):
            self._scan_one(view, hits)
        # Decoded blobs are scanned together (one pass over their joined text), then the ones that
        # decoded to text are searched for a second level (double base64, hex in base64...).
        level1: list[str] = []
        texts: list[str] = []
        for decoded, is_text in _decoded_blobs(text):
            key = hash(decoded)
            if key in seen:
                continue  # the same blob in another view of the request
            seen.add(key)
            level1.append(decoded)
            if is_text:
                texts.append(decoded)
        if level1:
            self._scan_one("\n".join(level1), hits, "encoded/")
        level2 = [d for t in texts for d, _ in _decoded_blobs(t)]
        if level2:
            self._scan_one("\n".join(level2), hits, "encoded/encoded/")
        return list(hits.values())

    def scan_request(self, body: bytes) -> list[dict[str, str]]:
        raw = body.decode("utf-8", "replace")
        texts = [raw]
        try:
            parts: list[str] = []
            values: list[str] = []
            _strings(json.loads(raw), parts, values)
            # Long strings written verbatim in the raw body (base64 media, mostly) are already
            # scanned there; the JSON views are for escapes (\u00e9) and values split across keys.
            keep = [x for x in parts if len(x) < 65_536 or json.dumps(x)[1:-1] != x]
            keep_values = [x for x in values if len(x) < 65_536 or json.dumps(x)[1:-1] != x]
            texts.append("\n".join(keep))
            texts.append(" ".join(keep_values))
        except (ValueError, RecursionError):
            pass
        hits: dict[tuple[str, str], dict[str, str]] = {}
        seen: set[int] = set()
        for t in texts:
            for h in self.scan_text(t, seen):
                hits.setdefault((h["kind"], h["value"]), h)
        return list(hits.values())


# --- request checks and accounting ------------------------------------------------------------

class RelayError(Exception):
    def __init__(self, status: int, message: str, should_retry: bool | None = None):
        super().__init__(message)
        self.status = status
        self.should_retry = should_retry


def _count_media(body: dict[str, Any], api: str) -> tuple[int, int]:
    """(images, pdf pages estimate) sent inline; raises RelayError on media by URL or file id."""
    images = pages = 0
    stack: list[Any] = [body.get("messages", []), body.get("system")]
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(node)
        elif isinstance(node, dict):
            t = node.get("type")
            if api == "anthropic" and t in ("image", "document"):
                src = node.get("source") or {}
                if src.get("type") in ("url", "file") or "file_id" in src:
                    raise RelayError(400, f"{t} by URL or file id is not accepted")
                if t == "image":
                    images += 1
                else:
                    data = str(src.get("data", ""))
                    try:
                        raw = base64.b64decode(data[: 12 * 1024 * 1024], validate=False)
                        pages += max(1, raw.count(b"/Type /Page") - raw.count(b"/Type /Pages"))
                    except (binascii.Error, ValueError):
                        pages += 1
            if api == "openai" and t == "image_url":
                url = str((node.get("image_url") or {}).get("url", ""))
                if not url.startswith("data:"):
                    raise RelayError(400, "image by URL is not accepted")
                images += 1
            stack.extend(v for v in node.values() if isinstance(v, (list, dict)))
    return images, pages


def validate_request(api: str, body: dict[str, Any]) -> tuple[str, int, int, int]:
    """Return (model, max_tokens, images, pdf_pages) or raise RelayError."""
    if body.get("stream"):
        raise RelayError(400, "streaming is not accepted")
    if body.get("mcp_servers"):
        raise RelayError(400, "MCP servers are not accepted")
    for tool in body.get("tools") or []:
        if isinstance(tool, dict) and tool.get("type") not in (None, "custom", "function"):
            raise RelayError(400, f"server tool {tool.get('type')!r} is not accepted")
    model = str(body.get("model", ""))
    if api == "anthropic" and model not in CLOUD_MODELS:
        raise RelayError(400, f"unknown model {model!r}")
    if api == "openai" and model != "local":
        raise RelayError(400, f"unknown model {model!r}")
    max_tokens = body.get("max_tokens", body.get("max_completion_tokens"))
    if api == "anthropic" and max_tokens is None:
        raise RelayError(400, "max_tokens is required")
    max_tokens = int(max_tokens or 1024)
    if max_tokens > MAX_TOKENS_LIMIT or max_tokens < 1:
        raise RelayError(400, f"max_tokens must be between 1 and {MAX_TOKENS_LIMIT}")
    images, pages = _count_media(body, api)
    return model, max_tokens, images, pages


def units(model: str, tokens_in: float, tokens_out: float) -> float:
    pin, pout = PRICES.get(model, (0.0, 0.0))
    return tokens_in / 1000 * pin + tokens_out / 1000 * pout


class Budget:
    def __init__(self, cap: float = BUDGET_CAP):
        self.cap = cap
        self.spent = 0.0
        self.reserved = 0.0
        self.lock = threading.Lock()

    def reserve(self, amount: float) -> None:
        with self.lock:
            if self.spent + self.reserved + amount > self.cap:
                raise RelayError(429, "budget: this call does not fit in what is left", should_retry=False)
            self.reserved += amount

    def settle(self, reserved: float, actual: float) -> None:
        with self.lock:
            self.reserved -= reserved
            self.spent += actual


# --- server -----------------------------------------------------------------------------------

@dataclass
class RelayState:
    scanner: LeakScanner
    log_path: Path | None
    budget: Budget = field(default_factory=Budget)
    semaphore: threading.BoundedSemaphore = field(default_factory=lambda: threading.BoundedSemaphore(MAX_CONCURRENT))
    canned: dict[str, Any] = field(default_factory=dict)
    forward: bool = False
    log_bodies: bool = False
    calls: int = 0
    leaks: int = 0
    refused: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)

    def record(self, entry: dict[str, Any]) -> None:
        with self.lock:
            self.calls += 1
            if entry.get("leaks"):
                self.leaks += 1
            if entry.get("status", 200) >= 400:
                self.refused += 1
            if self.log_path:
                self.log_path.parent.mkdir(parents=True, exist_ok=True)
                with open(self.log_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def summary(self) -> dict[str, Any]:
        return {"calls": self.calls, "units": round(self.budget.spent, 3), "leaks": self.leaks,
                "refused": self.refused}


def _canned_anthropic(state: RelayState, body: dict[str, Any], model: str) -> dict[str, Any]:
    conf = state.canned.get("anthropic", {})
    tools = [t for t in body.get("tools") or [] if isinstance(t, dict)]
    choice = body.get("tool_choice") or {}
    content: list[dict[str, Any]]
    if tools and choice.get("type") in ("tool", "any"):
        name = choice.get("name") or tools[0].get("name", "tool")
        content = [{"type": "tool_use", "id": "toolu_fake", "name": name, "input": conf.get("tool_input", {})}]
    else:
        content = [{"type": "text", "text": conf.get("text", "{}")}]
    return {"id": "msg_fake", "type": "message", "role": "assistant", "model": model, "content": content,
            "stop_reason": "tool_use" if content[0]["type"] == "tool_use" else "end_turn", "stop_sequence": None}


def _canned_openai(state: RelayState, body: dict[str, Any], model: str) -> dict[str, Any]:
    conf = state.canned.get("openai", {})
    return {"id": "chatcmpl-fake", "object": "chat.completion", "created": int(time.time()), "model": model,
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": conf.get("content", "{}")}}]}


def _forward(api: str, raw: bytes, headers: dict[str, str]) -> tuple[int, bytes, dict[str, str]]:
    import httpx

    if api == "anthropic":
        base = os.environ.get("FAKE_RELAY_ANTHROPIC_UPSTREAM", "https://api.anthropic.com").rstrip("/")
        key = os.environ.get("FAKE_RELAY_ANTHROPIC_KEY", "")
        url = base + "/v1/messages"
        out_headers = {"x-api-key": key, "anthropic-version": headers.get("anthropic-version", "2023-06-01"),
                       "content-type": "application/json"}
    else:
        base = os.environ.get("FAKE_RELAY_OPENAI_UPSTREAM", "http://127.0.0.1:11434/v1").rstrip("/")
        key = os.environ.get("FAKE_RELAY_OPENAI_KEY", "")
        url = base + "/chat/completions"
        out_headers = {"authorization": f"Bearer {key}", "content-type": "application/json"}
        # Point the "local" alias at a real local model name when given.
        local_name = os.environ.get("FAKE_RELAY_LOCAL_MODEL")
        if local_name:
            body = json.loads(raw)
            body["model"] = local_name
            raw = json.dumps(body).encode()
    r = httpx.post(url, content=raw, headers=out_headers, timeout=660)
    return r.status_code, r.content, {"content-type": r.headers.get("content-type", "application/json")}


def make_handler(state: RelayState) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "fake-relay/1"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:  # quiet; our own log is the JSONL
            return

        def _send(self, status: int, obj: dict[str, Any], extra: dict[str, str] | None = None) -> None:
            data = json.dumps(obj).encode()
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802
            if self.path.rstrip("/").endswith("/health") or self.path == "/":
                self._send(200, {"ok": True, **state.summary()})
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0].rstrip("/")
            if path.endswith("/v1/messages") or path == "/messages":
                api = "anthropic"
            elif path.endswith("/chat/completions"):
                api = "openai"
            else:
                self._send(404, {"error": "not found"})
                return
            length = int(self.headers.get("content-length") or 0)
            entry: dict[str, Any] = {"ts": time.time(), "api": api, "path": path, "bytes": length}
            if length > MAX_REQUEST_BYTES:
                self.rfile.read(min(length, MAX_REQUEST_BYTES * 2))
                entry.update(status=413, error="request above 8 MB")
                state.record(entry)
                self._send(413, {"error": {"type": "request_too_large", "message": "request above 8 MB"}})
                return
            raw = self.rfile.read(length)
            leaks = state.scanner.scan_request(raw)
            try:
                body = json.loads(raw)
                if not isinstance(body, dict):
                    raise ValueError("not an object")
                model, max_tokens, images, pages = validate_request(api, body)
            except (ValueError, RelayError) as exc:
                status = exc.status if isinstance(exc, RelayError) else 400
                entry.update(status=status, error=str(exc), leaks=leaks if api == "anthropic" else [])
                state.record(entry)
                self._report_leaks(api, leaks, "?")
                self._send(status, {"type": "error", "error": {"type": "invalid_request_error", "message": str(exc)}})
                return
            entry.update(model=model, max_tokens=max_tokens, images=images, pdf_pages=pages)
            # Personal data may go to the local model, never to a cloud model.
            entry["leaks"] = leaks if model in CLOUD_MODELS else []
            entry["local_personal_values"] = len(leaks) if model not in CLOUD_MODELS else 0
            self._report_leaks(api, entry["leaks"], model)
            est_in = len(raw) / 4 + images * TOKENS_PER_IMAGE + pages * TOKENS_PER_PDF_PAGE
            reserve = units(model, est_in, max_tokens)
            with state.semaphore:  # at most 4 at once; the others wait their turn
                try:
                    state.budget.reserve(reserve)
                except RelayError as exc:
                    entry.update(status=429, error=str(exc), units=0)
                    state.record(entry)
                    self._send(429, {"type": "error", "error": {"type": "rate_limit_error", "message": str(exc)}},
                               {"x-should-retry": "false"})
                    return
                actual = 0.0
                try:
                    if state.forward:
                        status, data, headers = _forward(api, raw, dict(self.headers))
                        try:
                            answer = json.loads(data)
                        except ValueError:
                            answer = {}
                        usage = answer.get("usage") or {}
                        t_in = usage.get("input_tokens", usage.get("prompt_tokens", est_in))
                        t_out = usage.get("output_tokens", usage.get("completion_tokens", 0))
                    else:
                        answer = (_canned_anthropic if api == "anthropic" else _canned_openai)(state, body, model)
                        status, t_in = 200, int(est_in)
                        t_out = max(1, len(json.dumps(answer)) // 4)
                        if api == "anthropic":
                            answer["usage"] = {"input_tokens": t_in, "output_tokens": t_out}
                        else:
                            answer["usage"] = {"prompt_tokens": t_in, "completion_tokens": t_out,
                                               "total_tokens": t_in + t_out}
                        data, headers = json.dumps(answer).encode(), {}
                    actual = units(model, float(t_in), float(t_out)) if status < 400 else 0.0
                except Exception as exc:  # noqa: BLE001 - upstream failure: charge the worst case
                    actual = reserve
                    status, data, headers = 502, json.dumps({"error": str(exc)}).encode(), {"x-should-retry": "false"}
                finally:
                    state.budget.settle(reserve, actual)
            entry.update(status=status, input_tokens=t_in if status < 400 else None, units=round(actual, 4))
            if state.log_bodies:
                entry["body"] = raw.decode("utf-8", "replace")
            state.record(entry)
            self.send_response(status)
            self.send_header("content-type", headers.get("content-type", "application/json"))
            self.send_header("content-length", str(len(data)))
            for k, v in headers.items():
                if k != "content-type":
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def _report_leaks(self, api: str, leaks: list[dict[str, str]], model: str) -> None:
            if leaks and (api == "anthropic"):
                desc = ", ".join(f"{h['kind']}:{h['value']} ({h['form']})" for h in leaks[:10])
                print(f"PII LEAK to {model}: {desc}", file=sys.stderr, flush=True)

    return Handler


def serve(state: RelayState, host: str, port: int) -> ThreadingHTTPServer:
    httpd = ThreadingHTTPServer((host, port), make_handler(state))
    httpd.daemon_threads = True
    return httpd


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Fake model relay with leak checks")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--log", type=Path, default=ROOT / "eval" / "out" / "relay.jsonl")
    ap.add_argument("--summary", type=Path, help="write a JSON summary here on exit")
    ap.add_argument("--seed", type=Path, action="append",
                    help="ERP seed JSON (repeatable; default mock_erp/seed.json and eval/cases/seed_extra.json)")
    ap.add_argument("--inbox", type=Path, action="append",
                    help="folder of .eml files (repeatable; default inbox/ and eval/cases/)")
    ap.add_argument("--extra-values", type=Path, action="append",
                    help="file of 'kind: value' lines to plant as well (repeatable; eval/cases/planted.txt "
                         "is always read when present)")
    ap.add_argument("--canned", type=Path, help='JSON {"anthropic": {"text": ..., "tool_input": {...}}, "openai": {"content": ...}}')
    ap.add_argument("--forward", action="store_true", help="forward to real upstream models")
    ap.add_argument("--log-bodies", action="store_true", help="also log request bodies (may hold personal data)")
    ap.add_argument("--budget", type=float, default=BUDGET_CAP)
    ap.add_argument("--scan-file", type=Path, help="only scan this file for planted values and exit")
    args = ap.parse_args(argv)

    seeds = args.seed or [ROOT / "mock_erp" / "seed.json", ROOT / "eval" / "cases" / "seed_extra.json"]
    inboxes = args.inbox or [ROOT / "inbox", ROOT / "eval" / "cases"]
    extras = (args.extra_values or []) + [ROOT / "eval" / "cases" / "planted.txt"]
    planted = build_planted(seeds, inboxes, extras)
    scanner = LeakScanner(planted)
    if args.scan_file:
        hits = scanner.scan_request(args.scan_file.read_bytes())
        for h in hits:
            print(f"PII LEAK: {h['kind']}:{h['value']} ({h['form']})")
        print(f"{len(planted.values)} planted values, {len(hits)} found")
        return 3 if hits else 0

    canned = json.loads(args.canned.read_text()) if args.canned else {}
    state = RelayState(scanner=scanner, log_path=args.log, budget=Budget(args.budget), canned=canned,
                       forward=args.forward, log_bodies=args.log_bodies)
    if args.log and args.log.exists():
        args.log.unlink()  # one log per run
    httpd = serve(state, args.host, args.port)
    print(f"fake relay on http://{args.host}:{args.port} ({len(planted.values)} planted values, "
          f"{'forward' if args.forward else 'canned'} mode)", file=sys.stderr, flush=True)

    def stop(*_: Any) -> None:
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        httpd.serve_forever()
    finally:
        httpd.server_close()
    summary = state.summary()
    print(f"fake relay: {summary}" + ("  PII LEAK DETECTED" if summary["leaks"] else ""), file=sys.stderr)
    if args.summary:
        args.summary.parent.mkdir(parents=True, exist_ok=True)
        args.summary.write_text(json.dumps(summary))
    return 3 if summary["leaks"] else 0


if __name__ == "__main__":
    sys.exit(main())
