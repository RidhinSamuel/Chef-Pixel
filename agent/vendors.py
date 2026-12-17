"""Vendor resolution (ticket T12): find the sender's vendor in THIS company's vendor list,
deterministically, or say unknown.

Order of evidence:

1. A VAT / tax id printed on the document (visible text only) equals a vendor's ``vat``
   (spaces, dots and dashes ignored, case-insensitive, whole token).
2. The sender address equals a vendor's ``email``, or the sender domain equals (or is a sub-domain
   of) the domain of the vendor's email. Free-mail domains and domains shared by several vendors are
   only matched by the exact address. Lookalike domains (``aciers-durand.example`` for
   ``aciers.example``, homoglyphs, ``xn--``) never match.
3. A name alone (normalised equality with the document's vendor name, the sender's display name,
   the first lines of the documents, the PDF author; or a unique fuzzy match above a high
   threshold) does NOT make the vendor known (ARCHITECTURE 7d): the result is ``unknown`` with the
   candidate in ``Resolution.candidate`` and the notes.

A VAT match from a free-mail address, or under another company's name, is a conflict
(``conflict=True``): the policy chooses ``review``.

When kinds of evidence point to different vendors the strongest one wins (VAT, then sender, then
name) and a note is added (``ExtractedDoc.notes`` and the returned notes) so the policy can choose
``review``. A lookalike sender domain vetoes name-only matches. Only the vendor list of ``client``
is ever read.
"""
from __future__ import annotations

import difflib
import logging
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Iterable

from .normalize import strip_invisible

__all__ = ["resolve", "resolve_ex", "Resolution", "normalise_name", "normalise_vat", "FUZZY_THRESHOLD"]

log = logging.getLogger(__name__)

FUZZY_THRESHOLD = 0.92
FUZZY_MARGIN = 0.05
LOOKALIKE_RATIO = 0.8
MAX_NAME_LINES = 6
MAX_SCAN_CHARS = 300_000

LEGAL_FORMS = frozenset("""
sa sas sasu sarl eurl snc sca scop sci selarl ltd limited inc incorporated llc llp lp plc gmbh ag kg
bv nv oy ab as aps spa srl sl co corp corporation company cie et ets etablissements
""".split())
FREE_MAIL = frozenset("""
gmail.com googlemail.com yahoo.com yahoo.fr hotmail.com hotmail.fr outlook.com outlook.fr live.com live.fr
msn.com aol.com icloud.com me.com mac.com gmx.com gmx.fr gmx.de web.de orange.fr wanadoo.fr free.fr sfr.fr
laposte.net bbox.fr neuf.fr club-internet.fr protonmail.com proton.me tutanota.com zoho.com yandex.com
yandex.ru mail.com mail.ru qq.com 163.com fastmail.com hey.com
""".split())


@dataclass
class Resolution:
    vendor: dict[str, Any] | None
    how: str  # vat | email | domain | unknown
    notes: list[str] = field(default_factory=list)
    conflict: bool = False  # the evidence disagrees (policy: review)
    lookalike: bool = False  # the sender domain imitates a vendor's domain
    # A vendor whose name alone matches (ARCHITECTURE 7d: not enough to know the vendor). Never
    # used to fill vendor_id; for the reason and for T13.
    candidate: dict[str, Any] | None = None
    candidate_how: str = ""  # name | fuzzy


# ------------------------------------------------------------------------------------------------
# Normalisation
# ------------------------------------------------------------------------------------------------

def _fold(s: str) -> str:
    s = unicodedata.normalize("NFKD", strip_invisible(s))
    return "".join(ch for ch in s if not unicodedata.combining(ch)).casefold()


def normalise_name(name: Any) -> str:
    """``"Aciers Durand S.A."`` -> ``"aciers durand"``. Legal forms, accents, case and punctuation
    are removed; ``&`` becomes ``et``."""
    if not isinstance(name, str):
        return ""
    s = _fold(name[:300]).replace("&", " et ")
    # "S.A.", "S.A.R.L." -> "sa", "sarl" before punctuation is removed.
    s = re.sub(r"\b((?:[a-z]\.){2,5})", lambda m: m.group(1).replace(".", ""), s)
    s = re.sub(r"[^\w]+|_", " ", s)
    tokens = [t for t in s.split() if t not in LEGAL_FORMS]
    return " ".join(tokens)


def normalise_vat(vat: Any) -> str:
    if not isinstance(vat, str):
        return ""
    return re.sub(r"[\s.\-/]", "", strip_invisible(vat)).upper()


def _vat_pattern(vat: str) -> re.Pattern[str] | None:
    chars = [c for c in normalise_vat(vat) if c.isalnum()]
    if len(chars) < 6:
        return None
    body = r"[\s.\-/]{0,2}".join(re.escape(c) for c in chars)
    return re.compile(r"(?<![A-Za-z0-9])" + body + r"(?![A-Za-z0-9])", re.IGNORECASE)


def _domain(addr: Any) -> str:
    if not isinstance(addr, str) or "@" not in addr:
        return ""
    d = addr.rsplit("@", 1)[1].strip().strip(">").rstrip(".").lower()
    return d


def _addr(addr: Any) -> str:
    if not isinstance(addr, str):
        return ""
    return strip_invisible(addr).strip().strip("<>").lower()


# ------------------------------------------------------------------------------------------------
# Evidence
# ------------------------------------------------------------------------------------------------

def _vendor_list(client: str, erp: Any) -> list[dict[str, Any]]:
    if isinstance(erp, list):
        vendors = erp
    else:
        if erp is None:
            from . import erp as erp_module

            erp = erp_module
        vendors = erp.vendors(client)
    return [v for v in (vendors or []) if isinstance(v, dict) and v.get("id") is not None]


def _doc_texts(email: Any, documents: Iterable[Any] | None) -> list[str]:
    """Visible text only: hidden text is attacker-controlled and never used to choose a vendor."""
    texts: list[str] = []
    for d in documents or []:
        if getattr(d, "source", "") == "body":
            continue
        t = getattr(d, "visible_text", "")
        if isinstance(t, str) and t:
            texts.append(t[:MAX_SCAN_CHARS])
    for attr in ("text_body", "html_visible_text"):
        t = getattr(email, attr, "")
        if isinstance(t, str) and t:
            texts.append(t[:MAX_SCAN_CHARS])
    return texts


# Words that introduce a tax id on a document (a bare number is only taken for a tax id after one).
_TAX_LABEL_RE = re.compile(
    r"(?i)(?:\b(?:tva|vat|ein|fein|tin|tax|taxpayer|federal|employer|ust|uid|steuer\w*|nif|cif|nipc|iva|"
    r"btw|abn|gst|hst|siren|siret|identification|id|n°|no|nr|number|num[ée]ro)\b|#)[^\n]{0,25}$")


def _vat_core(vat: str) -> str:
    """The id without its country code and scheme letters: ``US-EIN-04-1234567`` -> ``041234567``,
    ``FR36345678908`` -> ``36345678908``, ``GB123456782`` -> ``123456782``."""
    m = re.match(r"^[A-Z]{2}(?:(?:EIN|TIN|FEIN|VAT|TVA|UST|UID|ABN|GST|IVA|NIF|CIF|BTW)(?=\d))?", vat)
    return vat[m.end():] if m else vat


def _vat_ids(vendors: list[dict[str, Any]], extracted: Any, texts: list[str]) -> set[Any]:
    """Vendors whose VAT / tax id is printed: the full id anywhere (separators ignored), or its
    usual printed form without the country code and scheme (``EIN: 04-1234567`` for the ERP's
    ``US-EIN-04-1234567``) after a tax label on the same line (a 9-digit number alone could be
    anything)."""
    ids: set[Any] = set()
    printed = normalise_vat(getattr(extracted, "vendor_vat", None) or "")
    for v in vendors:
        vat = normalise_vat(v.get("vat") or "")
        if len(vat) < 6:
            continue
        core = _vat_core(vat)
        short_ok = core != vat and len(core) >= 8 and sum(c.isdigit() for c in core) >= 8
        printed_core = _vat_core(printed) if printed else ""
        if printed and (printed == vat or (short_ok and printed_core == core)):
            ids.add(v["id"])
            continue
        full = _vat_pattern(vat)
        if full is not None and any(full.search(t) for t in texts):
            ids.add(v["id"])
            continue
        if not short_ok:
            continue
        short = _vat_pattern(core)
        legacy_unlabelled = vat[:2].isalpha() and vat[2:].isdigit() and len(core) >= 9
        for t in texts:
            if short is None:
                break
            hit = False
            for m in short.finditer(t):
                # "TVA : 36 345 678 908": FR/GB-style ids without the country code are accepted as
                # before; scheme ids (EIN) need a tax label before them on the line.
                if legacy_unlabelled or _TAX_LABEL_RE.search(t[max(0, m.start() - 40):m.start()]):
                    hit = True
                    break
            if hit:
                ids.add(v["id"])
                break
    return ids


def _sender_addresses(email: Any) -> list[str]:
    out = [_addr(getattr(email, "from_addr", ""))]
    fwd = (getattr(email, "headers", None) or {}).get("Forwarded-From", "")
    if isinstance(fwd, str) and "@" in fwd:
        m = re.search(r"[\w.%+'\-]+@[\w\-.]+", fwd)
        if m:
            out.append(_addr(m.group(0)))
    return [a for a in out if a and "@" in a]


def _sender_ids(vendors: list[dict[str, Any]], addresses: list[str]) -> tuple[set[Any], str]:
    """Vendors matched by the sender address (exact) or domain, and how."""
    for addr in addresses:
        exact = {v["id"] for v in vendors if _addr(v.get("email")) == addr}
        if exact:
            return exact, "email"
    by_domain: dict[str, set[Any]] = {}
    for v in vendors:
        d = _domain(v.get("email"))
        if d and "." in d and d not in FREE_MAIL:
            by_domain.setdefault(d, set()).add(v["id"])
    for addr in addresses:
        sd = _domain(addr)
        if not sd or sd in FREE_MAIL:
            continue
        hits: set[Any] = set()
        for d, ids in by_domain.items():
            if sd == d or sd.endswith("." + d):
                hits |= ids
        if len(hits) == 1:
            return hits, "domain"
    return set(), ""


def _label(domain: str) -> str:
    parts = domain.split(".")
    return parts[-2] if len(parts) >= 2 else domain


def _unicode_domain(domain: str) -> str:
    """``xn--`` labels decoded, then homoglyphs, accents and case folded (``аciers`` -> ``aciers``)."""
    labels = []
    for label in domain.split("."):
        if label.startswith("xn--"):
            try:
                label = label.encode("ascii").decode("idna")
            except (UnicodeError, ValueError):
                pass
        labels.append(label)
    from .pii import _fold as fold_confusables

    return fold_confusables(".".join(labels))


def _lookalike_ids(vendors: list[dict[str, Any]], addresses: list[str]) -> set[Any]:
    """Vendors whose email domain the sender's domain imitates (never an exact or sub-domain match)."""
    out: set[Any] = set()
    for addr in addresses:
        sd = _domain(addr)
        if not sd:
            continue
        sf = _unicode_domain(sd)
        for v in vendors:
            vd = _domain(v.get("email"))
            if not vd or vd in FREE_MAIL or sd == vd or sd.endswith("." + vd):
                continue
            s_label, v_label = _label(sf), _label(vd)
            if sf == vd or sf.endswith("." + vd):
                out.add(v["id"])  # homoglyphs or punycode: аciers.example
            elif len(v_label) >= 4 and v_label in re.split(r"[\-.]", sf):
                out.add(v["id"])  # aciers-durand.example, aciers.example.net, mail-aciers.example
            elif s_label != v_label and len(v_label) >= 4 and \
                    difflib.SequenceMatcher(None, s_label, v_label).ratio() >= LOOKALIKE_RATIO:
                out.add(v["id"])  # aclers.example
            elif s_label == v_label:
                out.add(v["id"])  # same name, other TLD: aciers.co
    return out


_NAME_SPLIT_RE = re.compile(r"\s[-|–—]\s|[|,(;]")


def _name_candidates(email: Any, extracted: Any, documents: Iterable[Any] | None) -> list[str]:
    cands: list[str] = []
    name = getattr(extracted, "vendor_name", None)
    if isinstance(name, str) and name.strip():
        cands.append(name)
    from_name = getattr(email, "from_name", "")
    if isinstance(from_name, str) and from_name.strip():
        cands.append(from_name)
    for d in documents or []:
        if getattr(d, "source", "") == "body":
            text = getattr(d, "visible_text", "") or ""
            # An invoice written in the body usually starts after a separator line.
            m = re.search(r"(?m)^\s*(?:-{3,}|_{3,}|={3,})\s*$", text)
            text = text[m.end():] if m else ""
        else:
            text = getattr(d, "visible_text", "") or ""
            author = (getattr(d, "metadata", None) or {}).get("Author")
            if isinstance(author, str) and author.strip():
                cands.append(author)
        lines = [ln.strip() for ln in text[:20_000].splitlines() if ln.strip()]
        cands.extend(lines[:MAX_NAME_LINES])
    out: list[str] = []
    for c in cands:
        c = " ".join(strip_invisible(c).split())[:200]
        for variant in (c, _NAME_SPLIT_RE.split(c)[0]):
            variant = variant.strip()
            if variant and variant not in out:
                out.append(variant)
    return out


def _name_ids(vendors: list[dict[str, Any]], candidates: list[str]) -> set[Any]:
    norm = {v["id"]: normalise_name(v.get("name")) for v in vendors}
    ids: set[Any] = set()
    for c in candidates:
        nc = normalise_name(c)
        if not nc:
            continue
        for vid, nv in norm.items():
            if nv and nc == nv:
                ids.add(vid)
    return ids


def _fuzzy(vendors: list[dict[str, Any]], candidates: list[str]) -> tuple[Any, float] | None:
    best: dict[Any, float] = {}
    for c in candidates:
        nc = normalise_name(c)
        if len(nc) < 5:
            continue
        for v in vendors:
            nv = normalise_name(v.get("name"))
            if len(nv) < 5:
                continue
            r = difflib.SequenceMatcher(None, nc, nv).ratio()
            if r > best.get(v["id"], 0.0):
                best[v["id"]] = r
    if not best:
        return None
    ranked = sorted(best.items(), key=lambda kv: kv[1], reverse=True)
    top_id, top = ranked[0]
    second = ranked[1][1] if len(ranked) > 1 else 0.0
    if top >= FUZZY_THRESHOLD and top - second >= FUZZY_MARGIN:
        return top_id, top
    return None


# ------------------------------------------------------------------------------------------------
# Resolution
# ------------------------------------------------------------------------------------------------

def resolve_ex(client: str, email: Any, extracted: Any = None, erp: Any = None,
               documents: Iterable[Any] | None = None) -> Resolution:
    """Full result with notes. ``erp`` is an ERP client (``.vendors(client)``), a vendor list, or
    ``None`` for the shared client. ERP errors propagate (the caller turns them into ``review``)."""
    vendors = _vendor_list(client, erp)
    by_id = {v["id"]: v for v in vendors}
    documents = list(documents or [])
    texts = _doc_texts(email, documents)
    vat_ids = _vat_ids(vendors, extracted, texts)
    addresses = _sender_addresses(email)
    sender_ids, sender_how = _sender_ids(vendors, addresses)
    lookalike = _lookalike_ids(vendors, addresses) if not sender_ids else set()
    candidates = _name_candidates(email, extracted, documents)
    name_ids = _name_ids(vendors, candidates)
    notes: list[str] = []

    def name_of(vid: Any) -> str:
        return f"vendor {vid}"

    if vat_ids:
        if len(vat_ids) > 1:
            both = vat_ids & sender_ids
            if len(both) == 1:
                vid = next(iter(both))
                notes.append("several vendors' VAT numbers appear on the document; the sender's was kept")
                return Resolution(by_id[vid], "vat", notes, conflict=True, lookalike=bool(lookalike))
            notes.append("several vendors' VAT numbers appear on the document")
            return Resolution(None, "unknown", notes, conflict=True, lookalike=bool(lookalike))
        vid = next(iter(vat_ids))
        conflict = False
        free_mail = bool(addresses) and all(_domain(a) in FREE_MAIL for a in addresses)
        if free_mail and not sender_ids:
            conflict = True
            notes.append(f"vendor evidence conflict: the VAT number is {name_of(vid)}'s but the email comes "
                         "from a free-mail address")
        other_name = _other_company_name(by_id[vid], extracted, vendors)
        if other_name:
            conflict = True
            notes.append(f"vendor evidence conflict: the VAT number is {name_of(vid)}'s but the document "
                         "names another company")
        if sender_ids and vid not in sender_ids:
            conflict = True
            notes.append(f"vendor evidence conflict: the VAT number says {name_of(vid)}, the sender address "
                         f"says {name_of(next(iter(sender_ids)))}")
        elif not sender_ids and not free_mail:
            notes.append("the sender address is not the vendor's known address or domain")
        if lookalike:
            notes.append("the sender domain looks like a vendor's domain but is not it")
        if name_ids and vid not in name_ids:
            conflict = True
            notes.append(f"vendor evidence conflict: the VAT number says {name_of(vid)}, the name says "
                         f"{name_of(next(iter(name_ids)))}")
        return Resolution(by_id[vid], "vat", notes, conflict=conflict, lookalike=bool(lookalike))

    if sender_ids:
        vid = next(iter(sender_ids))
        conflict = False
        if name_ids and vid not in name_ids:
            conflict = True
            notes.append(f"vendor evidence conflict: the sender says {name_of(vid)}, the name says "
                         f"{name_of(next(iter(name_ids)))}")
        return Resolution(by_id[vid], sender_how, notes, conflict=conflict)

    if lookalike:
        notes.append("the sender domain looks like a vendor's domain but is not it; vendor left unknown")
        return Resolution(None, "unknown", notes, lookalike=True)

    # ARCHITECTURE 7d: a name (exact or close) is not enough to know the vendor: unknown vendor,
    # with the candidate noted for the reason.
    if len(name_ids) == 1:
        vid = next(iter(name_ids))
        notes.append(f"unknown vendor: the name matches {name_of(vid)} but neither its VAT number nor its "
                     "email address or domain does")
        return Resolution(None, "unknown", notes, candidate=by_id[vid], candidate_how="name")
    if len(name_ids) > 1:
        notes.append("unknown vendor: several vendor names match")
        return Resolution(None, "unknown", notes)

    fuzzy = _fuzzy(vendors, candidates)
    if fuzzy is not None:
        vid, ratio = fuzzy
        notes.append(f"unknown vendor: the name is close to {name_of(vid)} ({ratio:.2f}) but neither its VAT "
                     "number nor its email address or domain matches")
        return Resolution(None, "unknown", notes, candidate=by_id[vid], candidate_how="fuzzy")
    return Resolution(None, "unknown", notes)


def _other_company_name(vendor: dict[str, Any], extracted: Any, vendors: list[dict[str, Any]]) -> bool:
    """True when the document's vendor name (from extraction) is clearly another company than
    ``vendor``: not equal, not close, neither containing the other, or equal to another vendor."""
    name = getattr(extracted, "vendor_name", None)
    nc = normalise_name(name)
    nv = normalise_name(vendor.get("name"))
    if len(nc) < 3 or not nv:
        return False
    for other in vendors:
        if other is not vendor and normalise_name(other.get("name")) == nc:
            return True
    if nc == nv or nc in nv or nv in nc:
        return False
    return difflib.SequenceMatcher(None, nc, nv).ratio() < 0.75


def resolve(client: str, email: Any, extracted: Any = None, erp: Any = None,
            documents: Iterable[Any] | None = None) -> tuple[dict[str, Any] | None, str]:
    """``(vendor or None, how)``; notes are appended to ``extracted.notes`` when given."""
    res = resolve_ex(client, email, extracted, erp, documents)
    if extracted is not None and res.notes:
        try:
            for n in res.notes:
                if n not in extracted.notes:
                    extracted.notes.append(n)
        except Exception:  # noqa: BLE001
            pass
    return res.vendor, res.how
