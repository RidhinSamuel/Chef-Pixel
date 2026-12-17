"""Email ingestion (ticket T03): every ``INBOX_DIR/<client>/*.eml`` becomes an ``Email``.

Robustness rules: never raise on one email (unreadable files, broken MIME, unknown charsets, bad
base64, huge parts, deeply nested HTML); return an ``Email`` with whatever could be read and a
short note in ``Email.errors``. Nothing here logs personal data.
"""
from __future__ import annotations

import binascii
import codecs
import functools
import logging
import os
import quopri
import re
import time
from email import policy
from email.header import decode_header, make_header
from email.message import Message
from email.parser import BytesParser
from email.utils import getaddresses
from pathlib import Path
from typing import Any

from .models import Attachment, Email, canonical_client
from .normalize import has_invisible, strip_invisible

__all__ = ["list_emails", "parse_email", "parse_email_bytes", "split_html", "split_html_ex"]

log = logging.getLogger(__name__)

MAX_EMAIL_BYTES = 40 * 1024 * 1024  # an .eml above this is truncated (parsing stays bounded)
MAX_PARTS = 300  # MIME parts walked per email
MAX_ATTACHMENTS = 50
MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024
MAX_TEXT_CHARS = 1_000_000  # per body kind (plain, html visible, html hidden)
MAX_HTML_CHARS = 2_000_000  # html parsed per part
MAX_HTML_TOTAL_CHARS = 4_000_000  # html analysed for hidden text per email (all parts together)
HTML_ANALYSIS_SECONDS = 2.0  # CPU time (this thread) for hidden-text analysis per email, all parts
MIN_INLINE_BLOB_CHARS = 256  # data: URIs at least this long are dropped before the HTML size caps
MIN_BARE_BLOB_CHARS = 10_000  # so are bare base64-like runs (no spaces) at least this long
MAX_UU_LINES = 400_000  # uuencoded lines decoded per body
MAX_HEADER_CHARS = 2_000

KEPT_HEADERS = ("Subject", "From", "Reply-To", "To", "Cc", "Date", "Return-Path", "Message-ID", "Sender")


# --- Listing ----------------------------------------------------------------------------------

def list_emails(inbox_dir: str | os.PathLike[str]) -> list[tuple[str, str]]:
    """``[(client, path), ...]`` for every ``<inbox>/<client>/*.eml``, sorted by (client, id).

    Any sub-folder is a client (unknown names are still processed). A known company folder is
    returned under its canonical name (``Nord`` -> ``nord``). One email id never comes back twice
    for the same company, and an email in an unknown folder whose id a company folder already has
    is skipped: the result file is matched by id alone, so a second line for that id would override
    or contradict the real one. Hidden entries and non-.eml files are ignored; the extension check
    is case-insensitive. A missing inbox gives ``[]``.
    """
    root = Path(inbox_dir)
    found: list[tuple[int, str, str, str]] = []  # (rank, client, id, path)
    try:
        client_dirs = sorted((d for d in root.iterdir() if d.is_dir() and not d.name.startswith(".")),
                             key=lambda d: d.name)
    except OSError as exc:
        log.warning("cannot list inbox: %s", type(exc).__name__)
        return []
    for d in client_dirs:
        canon = canonical_client(d.name)
        # Rank: 0 exact company folder, 1 case / spacing variant of one, 2 unknown folder.
        rank = 2 if canon is None else (0 if d.name == canon else 1)
        client = canon or d.name
        try:
            entries = list(d.iterdir())
        except OSError as exc:
            log.warning("cannot list a client folder: %s", type(exc).__name__)
            continue
        for f in entries:
            if f.name.startswith(".") or f.suffix.lower() != ".eml":
                continue
            try:
                if not f.is_file():
                    continue
            except OSError:
                continue
            found.append((rank, client, f.name[: -len(f.suffix)], str(f)))
    found.sort(key=lambda t: (t[0], t[1], t[2], t[3]))
    out: list[tuple[str, str, str]] = []
    seen_known: set[str] = set()
    seen: set[tuple[str, str]] = set()
    seen_unknown: set[str] = set()
    skipped = 0
    for rank, client, email_id, path in found:
        key = email_id
        if (client, key) in seen:
            skipped += 1  # the same company and id twice (case-variant company folders)
            continue
        if rank == 2 and (key in seen_known or key in seen_unknown):
            skipped += 1  # unknown folder: never a second line for an id already listed
            continue
        seen.add((client, key))
        (seen_unknown if rank == 2 else seen_known).add(key)
        out.append((client, email_id, path))
    if skipped:
        log.warning("inbox: %d duplicate email id(s) skipped", skipped)
    out.sort(key=lambda t: (t[0], t[1]))
    return [(client, path) for client, _id, path in out]


# --- Parsing ----------------------------------------------------------------------------------

def parse_email(client: str, path: str | os.PathLike[str]) -> Email:
    """Parse one ``.eml``. Never raises."""
    p = Path(path)
    email_id = p.name[: -len(p.suffix)] if p.suffix else p.name
    try:
        with open(p, "rb") as fh:
            raw = fh.read(MAX_EMAIL_BYTES + 1)
    except OSError as exc:
        return Email(id=email_id, client=client, path=str(p), errors=[f"cannot read file: {type(exc).__name__}"])
    errors: list[str] = []
    if len(raw) > MAX_EMAIL_BYTES:
        raw = raw[:MAX_EMAIL_BYTES]
        errors.append("email larger than the size limit, truncated")
    em = parse_email_bytes(raw, email_id=email_id, client=client, path=str(p))
    em.errors[:0] = [e for e in errors if e not in em.errors]
    return em


def parse_email_bytes(raw: bytes, *, email_id: str, client: str, path: str = "") -> Email:
    """Parse raw RFC 822 bytes. Never raises."""
    canon = canonical_client(client)
    # A known company is stored under its canonical name ("Nord" -> "nord"), as the ERP expects.
    em = Email(id=email_id, client=canon or client, path=path)
    if canon is None:
        # Still processed (T03); the result line falls back to a schema-valid client (T02/T14).
        _note(em, "unknown company folder")
    try:
        msg = BytesParser(policy=policy.default).parsebytes(raw)
    except Exception as exc:  # noqa: BLE001 - the parser is lenient, but never trust it fully
        _note(em, f"unparseable email: {type(exc).__name__}")
        em.text_body = _decode_bytes(raw[:MAX_TEXT_CHARS], None)
        _finish_text(em)
        return em
    try:
        _fill(em, msg)
    except Exception as exc:  # noqa: BLE001
        _note(em, f"partial parse: {type(exc).__name__}")
    try:
        _finish_text(em)
    except Exception as exc:  # noqa: BLE001
        _note(em, f"partial parse: {type(exc).__name__}")
    return em


def _note(em: Email, message: str) -> None:
    """Record a problem once (never personal data)."""
    if message not in em.errors and len(em.errors) < 50:
        em.errors.append(message)


def _finish_text(em: Email) -> None:
    """Remove zero-width / invisible characters from every text field, remembering they were there."""
    flag = em.invisible_chars
    for name in ("subject", "from_name", "text_body", "html_visible_text", "html_hidden_text"):
        value = getattr(em, name)
        if value and has_invisible(value):
            flag = True
            setattr(em, name, strip_invisible(value))
    for k, v in list(em.headers.items()):
        if v and has_invisible(v):
            flag = True
            em.headers[k] = strip_invisible(v)
    for a in em.attachments:
        if a.filename and has_invisible(a.filename):
            flag = True
            a.filename = strip_invisible(a.filename)
    em.invisible_chars = flag


def _fill(em: Email, msg: Message) -> None:
    for name in KEPT_HEADERS:
        value = _header(msg, name)
        if value is not None:
            em.headers[name] = value
    em.subject = em.headers.get("Subject", "")
    em.date = em.headers.get("Date", "")
    from_list = _addresses(em.headers.get("From", ""))
    if from_list:
        em.from_name, em.from_addr = from_list[0]
    em.reply_to = ", ".join(a for _, a in _addresses(em.headers.get("Reply-To", "")) if a)
    em.to = ", ".join(a for _, a in _addresses(em.headers.get("To", "")) if a)

    plain: list[str] = []
    visible: list[str] = []
    hidden: list[str] = []
    counter: dict[str, Any] = {"parts": 0, "unnamed": 0, "html_chars": 0, "html_budget": HtmlBudget()}
    _walk(msg, em, plain, visible, hidden, counter, top=True)
    em.text_body = _cap("\n\n".join(t for t in plain if t.strip()))
    em.html_visible_text = _cap("\n\n".join(t for t in visible if t.strip()))
    em.html_hidden_text = _cap("\n".join(t for t in hidden if t.strip()))


def _walk(msg: Message, em: Email, plain: list[str], visible: list[str], hidden: list[str],
          counter: dict[str, Any], top: bool) -> None:
    """Iterative walk over the MIME tree (forwarded ``message/rfc822`` parts included)."""
    stack: list[tuple[Message, bool]] = [(msg, top)]
    while stack:
        part, is_top = stack.pop()
        counter["parts"] += 1
        if counter["parts"] > MAX_PARTS:
            _note(em, "too many MIME parts, the rest was ignored")
            return
        try:
            ctype = (part.get_content_type() or "text/plain").lower()
        except Exception:  # noqa: BLE001
            ctype = "application/octet-stream"
        filename = _filename(part)
        disposition = _disposition(part)

        if ctype == "message/rfc822":
            inner = _inner_messages(part, em)
            if inner:
                for sub in inner:
                    plain.append(_forward_marker(sub))
                    if "Forwarded-From" not in em.headers:
                        fwd = _header(sub, "From")
                        if fwd:
                            em.headers["Forwarded-From"] = fwd
                # Children are pushed in reverse so they come out in document order.
                for sub in reversed(inner):
                    stack.append((sub, False))
                continue
        if part.is_multipart():
            payload = part.get_payload()
            if isinstance(payload, list):
                for sub in reversed(payload):
                    if isinstance(sub, Message):
                        stack.append((sub, False))
            continue
        if ctype.startswith("multipart/"):
            # A multipart type the parser could not split (no or wrong boundary): its text is
            # read as a plain body so nothing it says (an invoice, an injection) is lost.
            _note(em, "multipart part without a usable boundary, read as text")
            plain.append(_plain_body(_decode_bytes(_payload_bytes(part, em), _charset(part)), em, counter))
            continue

        is_body = ctype in ("text/plain", "text/html") and not filename and disposition != "attachment"
        if is_body:
            data = _payload_bytes(part, em)
            text = _decode_bytes(data, _charset(part))
            if ctype == "text/plain":
                plain.append(_plain_body(text, em, counter))
            else:
                vis, hid = _html_body(text, em, counter)
                visible.append(vis)
                hidden.append(hid)
            continue

        if len(em.attachments) >= MAX_ATTACHMENTS:
            _note(em, "too many attachments, the rest was ignored")
            continue
        data = _payload_bytes(part, em)
        if len(data) > MAX_ATTACHMENT_BYTES:
            _note(em, "attachment larger than the size limit, truncated")
            data = data[:MAX_ATTACHMENT_BYTES]
        if not filename:
            counter["unnamed"] += 1
            filename = f"part-{counter['unnamed']}{_guess_ext(ctype)}"
        em.attachments.append(Attachment(filename=filename, content_type=ctype, data=data))


def _html_body(text: str, em: Email, counter: dict[str, Any]) -> tuple[str, str]:
    """Split one HTML part, within the per-email budgets for hidden-text analysis (characters and
    CPU time, shared by all HTML parts). HTML beyond a budget is not analysed: its text goes to the
    hidden side (it cannot be shown as checked). Inline blobs (``data:`` URIs) are dropped first so
    an inline logo does not push the invoice text past the size cap."""
    text = strip_inline_blobs(text)
    budget: HtmlBudget = counter.setdefault("html_budget", HtmlBudget())
    left = MAX_HTML_TOTAL_CHARS - counter["html_chars"]
    cut = max(0, min(left, MAX_HTML_CHARS))
    expired = budget.expired()
    if expired:
        cut = 0
        _note(em, "HTML analysis time limit reached, the rest was not analysed for hidden text")
    analysed, rest = text[:cut], text[cut:]
    counter["html_chars"] += len(analysed)
    vis, hid = "", ""
    if analysed:
        vis, hid, flag = split_html_ex(analysed, budget=budget)
        if flag:
            em.invisible_chars = True
        if budget.cut_short:
            _note(em, "HTML analysis time limit reached, the rest was not analysed for hidden text")
    if rest:
        if not expired:
            _note(em, "HTML beyond the size limit was not analysed for hidden text")
        tail = _tidy(_strip_tags(rest[:MAX_TEXT_CHARS]))
        hid = (hid + "\n" + tail) if hid else tail
    return vis, hid


_UU_BEGIN_RE = re.compile(r"begin(-base64)? [0-7]{3,4} ([^\r\n]{1,255})")


def _plain_body(text: str, em: Email, counter: dict[str, Any]) -> str:
    """Text of a plain body; uuencoded (or ``begin-base64``) files inside it become attachments."""
    if "begin " not in text and "begin-base64 " not in text:
        return text
    lines = text.split("\n")
    kept: list[str] = []
    i = 0
    n = len(lines)
    while i < n:
        m = _UU_BEGIN_RE.fullmatch(lines[i].rstrip("\r"))
        if not m:
            kept.append(lines[i])
            i += 1
            continue
        b64 = bool(m.group(1))
        end_marker = "====" if b64 else "end"
        j = i + 1
        chunks: list[bytes] = []
        ok = True
        size = 0
        while j < n and j - i <= MAX_UU_LINES:
            ln = lines[j].rstrip("\r")
            if ln.strip() == end_marker:
                break
            if ln and not (not b64 and ln in ("`", " ")):
                try:
                    chunk = binascii.a2b_base64(ln) if b64 else binascii.a2b_uu(ln)
                except (binascii.Error, ValueError):
                    ok = False
                    break
                size += len(chunk)
                if size <= MAX_ATTACHMENT_BYTES:
                    chunks.append(chunk)
            j += 1
        if not ok or j >= n or lines[j].strip() != end_marker:
            kept.append(lines[i])  # not a valid block: keep it as text
            i += 1
            continue
        name = _safe_name(m.group(2))
        if len(em.attachments) >= MAX_ATTACHMENTS:
            _note(em, "too many attachments, the rest was ignored")
        else:
            if size > MAX_ATTACHMENT_BYTES:
                _note(em, "attachment larger than the size limit, truncated")
            em.attachments.append(Attachment(filename=name, content_type=_guess_type(name), data=b"".join(chunks)))
        kept.append(f"[uuencoded attachment: {name}]")
        i = j + 1
    return "\n".join(kept)


def _safe_name(name: str) -> str:
    name = _strip_controls(" ".join(str(name).split())).replace("/", "_").replace("\\", "_")
    return name[:255] or "attachment.bin"


def _guess_type(name: str) -> str:
    ext = os.path.splitext(name.lower())[1]
    for ctype, e in _EXT.items():
        if e == ext:
            return ctype
    if ext in (".jpeg",):
        return "image/jpeg"
    return "application/octet-stream"


def _inner_messages(part: Message, em: Email) -> list[Message]:
    """The message(s) inside a ``message/rfc822`` part (forwarded email)."""
    try:
        payload = part.get_payload()
    except Exception:  # noqa: BLE001
        return []
    cte = str(part.get("Content-Transfer-Encoding", "") or "").strip().lower()
    if isinstance(payload, list) and cte in ("base64", "quoted-printable") and len(payload) == 1:
        # Encoded forwarded message (not allowed by RFC 2046, seen in the wild): the parser left
        # the encoded text as the body of a header-less message. Decode and parse it ourselves.
        try:
            encoded = payload[0].get_payload()
            if isinstance(encoded, str):
                data = (binascii.a2b_base64(encoded.encode("ascii", "ignore")) if cte == "base64"
                        else quopri.decodestring(encoded.encode("utf-8", "replace")))
                return [BytesParser(policy=policy.default).parsebytes(data[:MAX_EMAIL_BYTES])]
        except Exception:  # noqa: BLE001 - fall back to the message as parsed
            pass
    if isinstance(payload, list):
        return [m for m in payload if isinstance(m, Message)]
    # Some mailers base64-encode the forwarded message: decode and parse it ourselves.
    data = _payload_bytes(part, em)
    if not data:
        return []
    try:
        return [BytesParser(policy=policy.default).parsebytes(data[:MAX_EMAIL_BYTES])]
    except Exception:  # noqa: BLE001
        return []


def _forward_marker(sub: Message) -> str:
    lines = ["---------- Forwarded message ----------"]
    for name in ("From", "Date", "Subject", "To"):
        value = _header(sub, name)
        if value:
            lines.append(f"{name}: {value}")
    return "\n".join(lines)


# --- Header helpers ---------------------------------------------------------------------------

def _header(msg: Message, name: str) -> str | None:
    """Decoded header value, never raising (falls back to the raw text)."""
    raw = None
    try:
        for k, v in msg.raw_items():
            if k.lower() == name.lower():
                raw = v
                break
    except Exception:  # noqa: BLE001
        raw = None
    if raw is None:
        return None
    if not isinstance(raw, str):
        raw = str(raw)
    raw = _fix_8bit(raw)
    raw = raw.replace("\r", "").replace("\n", " ")[: MAX_HEADER_CHARS * 2]
    try:
        value = str(make_header(decode_header(raw)))
    except Exception:  # noqa: BLE001 - unknown charset, broken encoded word, ...
        try:
            value = "".join(
                _decode_bytes(chunk, cs) if isinstance(chunk, bytes) else chunk
                for chunk, cs in decode_header(raw)
            )
        except Exception:  # noqa: BLE001
            value = raw
    value = _strip_controls(" ".join(value.split()))
    return value[:MAX_HEADER_CHARS]


_SURROGATE_RE = re.compile("[\udc80-\udcff]")


def _fix_8bit(value: str) -> str:
    """Raw 8-bit header bytes (RFC 6532 UTF-8, or legacy cp1252) come back from the parser as
    surrogate escapes: decode them for real."""
    if not _SURROGATE_RE.search(value):
        return value
    try:
        data = value.encode("utf-8", "surrogateescape")
    except UnicodeEncodeError:
        return _SURROGATE_RE.sub("\ufffd", value)
    for cs in ("utf-8", "cp1252"):
        try:
            return data.decode(cs)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace")


def _addresses(value: str) -> list[tuple[str, str]]:
    if not value:
        return []
    try:
        pairs = getaddresses([value])
    except Exception:  # noqa: BLE001
        return []
    out = []
    for name, addr in pairs:
        name = (name or "").strip().strip('"').strip()
        addr = (addr or "").strip().strip("<>").strip()
        if "@" not in addr:
            if not name and addr:
                name, addr = addr, ""
        if name or addr:
            out.append((name, addr.lower()))
    return out[:50]


def _filename(part: Message) -> str:
    name = None
    try:
        name = part.get_filename()
    except Exception:  # noqa: BLE001
        name = None
    if not name:
        try:
            name = part.get_param("name", header="content-type")
            if isinstance(name, tuple):  # RFC 2231 (charset, language, value)
                name = codecs.decode(name[2].encode("latin-1", "replace"), name[0] or "utf-8", "replace") if name[0] else name[2]
        except Exception:  # noqa: BLE001
            name = None
    if not name:
        return ""
    name = str(name)
    try:
        name = str(make_header(decode_header(name)))
    except Exception:  # noqa: BLE001
        pass
    # Keep the name readable for security checks, but never usable as a path.
    name = _strip_controls(" ".join(name.split())).replace("/", "_").replace("\\", "_")
    return name[:255]


def _disposition(part: Message) -> str | None:
    try:
        return part.get_content_disposition()
    except Exception:  # noqa: BLE001
        return None


def _charset(part: Message) -> str | None:
    try:
        cs = part.get_content_charset()
    except Exception:  # noqa: BLE001
        return None
    return cs or None


def _payload_bytes(part: Message, em: Email) -> bytes:
    try:
        data = part.get_payload(decode=True)
    except Exception:  # noqa: BLE001
        data = None
    if isinstance(data, bytes):
        return data
    # Fall back to the undecoded payload.
    try:
        payload = part.get_payload()
    except Exception:  # noqa: BLE001
        payload = None
    if isinstance(payload, str):
        _note(em, "a part could not be decoded, raw content kept")
        return payload.encode("utf-8", "replace")
    if isinstance(payload, bytes):
        return payload
    return b""


_TEXT_FALLBACKS = ("utf-8", "cp1252")


def _decode_bytes(data: bytes, charset: str | None) -> str:
    """Decode with the declared charset, then UTF-8, then cp1252 with replacement."""
    if not data:
        return ""
    tried: list[str] = []
    if charset:
        cs = charset.strip().strip('"').lower()
        try:
            codecs.lookup(cs)
            tried.append(cs)
        except LookupError:
            pass
    for cs in tried + [c for c in _TEXT_FALLBACKS if c not in tried]:
        try:
            return _strip_controls(data.decode(cs))
        except (UnicodeDecodeError, LookupError, ValueError):
            continue
    first = tried[0] if tried else "utf-8"
    try:
        return _strip_controls(data.decode(first, errors="replace"))
    except Exception:  # noqa: BLE001
        return _strip_controls(data.decode("utf-8", errors="replace"))


_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _strip_controls(s: str) -> str:
    return _CONTROL_RE.sub("", s)


def _cap(s: str) -> str:
    return s if len(s) <= MAX_TEXT_CHARS else s[:MAX_TEXT_CHARS]


_EXT = {
    "application/pdf": ".pdf",
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/tiff": ".tif",
    "image/webp": ".webp",
    "text/plain": ".txt",
    "text/html": ".html",
    "text/csv": ".csv",
    "message/rfc822": ".eml",
}


def _guess_ext(ctype: str) -> str:
    return _EXT.get(ctype, ".bin")


# --- HTML: visible and hidden text ------------------------------------------------------------
#
# Cost: every step below is linear in the input or bounded by a cap. CSS is scanned once for braces
# (no regex that rescans), selectors are matched with soupsieve within a node-visit budget, and the
# HTML analysed per email is capped (MAX_HTML_TOTAL_CHARS, enforced by the caller).

_BLOCK_TAGS = frozenset(
    "address article aside blockquote br dd details div dl dt fieldset figcaption figure footer form "
    "h1 h2 h3 h4 h5 h6 header hr li main nav ol p pre section summary table tbody thead tfoot tr ul".split()
)
_CELL_TAGS = frozenset(("td", "th"))
# Never rendered as text; their text goes to the hidden side (attackers hide instructions there).
_NON_RENDERED = frozenset(("script", "noscript", "template", "title", "textarea", "head", "object", "iframe"))

MAX_CSS_CHARS = 200_000  # per <style> block
MAX_CSS_TOTAL_CHARS = 1_000_000  # per HTML document
MAX_CSS_RULES = 5_000  # per HTML document
MAX_SELECTOR_CHARS = 500
MIN_CONTRAST = 1.4  # text below this contrast ratio against its background is hidden (WCAG ratio)

_BRACE_RE = re.compile(r"[{}]")
_CSS_CONTENT_RE = re.compile(r"content\s*:\s*(['\"])([^'\"]{1,500})\1")
_VAR_RE = re.compile(r"var\(\s*(--[\w-]{1,100})\s*(?:,\s*([^()]{0,200}))?\)")
_CUSTOM_PROP_RE = re.compile(r"(--[\w-]{1,100})\s*:\s*([^;{}]{0,200})")
_COLOR_TOKEN_RE = re.compile(
    r"#[0-9a-f]{3,8}\b|(?:rgba?|hsla?|hwb|lab|lch|oklab|oklch|color)\([^()]{0,200}\)|\b[a-z]{3,20}\b")
_SIZE_RE = re.compile(r"^(-?[\d.]+)\s*(px|pt|em|rem|%|vw|vh|ex|ch)?$")
_FONT_SIZE_IN_SHORTHAND_RE = re.compile(r"(?:^|\s)(-?[\d.]+(?:px|pt|em|rem|%|vw|vh)?)(?=/|\s|$)")
_NUM_PCT_RE = re.compile(r"(-?[\d.]+)\s*(%|px)?")
_PSEUDO_ELEMENT_RE = re.compile(r"::|:(?:before|after|first-line|first-letter|marker|placeholder|selection)\b", re.I)
_USER_ACTION_RE = re.compile(r":(?:hover|focus|focus-within|focus-visible|active|visited|target|checked)\b", re.I)
_PSEUDO_CLASS_RE = re.compile(r":[\w-]{1,40}(?:\([^()]{0,200}\))?")

# Properties that can hide text; rules without any of them are not matched against the document.
_RELEVANT_PROPS = frozenset(
    "display visibility opacity font-size font color background background-color height max-height width "
    "max-width overflow left top right text-indent margin-left margin-top position clip clip-path transform "
    "-webkit-text-fill-color mso-hide zoom".split()
)

_NAMED_HEX = (
    "aliceblue=f0f8ff antiquewhite=faebd7 aqua=00ffff aquamarine=7fffd4 azure=f0ffff beige=f5f5dc bisque=ffe4c4 "
    "black=000000 blanchedalmond=ffebcd blue=0000ff blueviolet=8a2be2 brown=a52a2a burlywood=deb887 "
    "cadetblue=5f9ea0 chartreuse=7fff00 chocolate=d2691e coral=ff7f50 cornflowerblue=6495ed cornsilk=fff8dc "
    "crimson=dc143c cyan=00ffff darkblue=00008b darkcyan=008b8b darkgoldenrod=b8860b darkgray=a9a9a9 "
    "darkgreen=006400 darkgrey=a9a9a9 darkkhaki=bdb76b darkmagenta=8b008b darkolivegreen=556b2f darkorange=ff8c00 "
    "darkorchid=9932cc darkred=8b0000 darksalmon=e9967a darkseagreen=8fbc8f darkslateblue=483d8b "
    "darkslategray=2f4f4f darkslategrey=2f4f4f darkturquoise=00ced1 darkviolet=9400d3 deeppink=ff1493 "
    "deepskyblue=00bfff dimgray=696969 dimgrey=696969 dodgerblue=1e90ff firebrick=b22222 floralwhite=fffaf0 "
    "forestgreen=228b22 fuchsia=ff00ff gainsboro=dcdcdc ghostwhite=f8f8ff gold=ffd700 goldenrod=daa520 gray=808080 "
    "green=008000 greenyellow=adff2f grey=808080 honeydew=f0fff0 hotpink=ff69b4 indianred=cd5c5c indigo=4b0082 "
    "ivory=fffff0 khaki=f0e68c lavender=e6e6fa lavenderblush=fff0f5 lawngreen=7cfc00 lemonchiffon=fffacd "
    "lightblue=add8e6 lightcoral=f08080 lightcyan=e0ffff lightgoldenrodyellow=fafad2 lightgray=d3d3d3 "
    "lightgreen=90ee90 lightgrey=d3d3d3 lightpink=ffb6c1 lightsalmon=ffa07a lightseagreen=20b2aa "
    "lightskyblue=87cefa lightslategray=778899 lightslategrey=778899 lightsteelblue=b0c4de lightyellow=ffffe0 "
    "lime=00ff00 limegreen=32cd32 linen=faf0e6 magenta=ff00ff maroon=800000 mediumaquamarine=66cdaa "
    "mediumblue=0000cd mediumorchid=ba55d3 mediumpurple=9370db mediumseagreen=3cb371 mediumslateblue=7b68ee "
    "mediumspringgreen=00fa9a mediumturquoise=48d1cc mediumvioletred=c71585 midnightblue=191970 mintcream=f5fffa "
    "mistyrose=ffe4e1 moccasin=ffe4b5 navajowhite=ffdead navy=000080 oldlace=fdf5e6 olive=808000 olivedrab=6b8e23 "
    "orange=ffa500 orangered=ff4500 orchid=da70d6 palegoldenrod=eee8aa palegreen=98fb98 paleturquoise=afeeee "
    "palevioletred=db7093 papayawhip=ffefd5 peachpuff=ffdab9 peru=cd853f pink=ffc0cb plum=dda0dd powderblue=b0e0e6 "
    "purple=800080 rebeccapurple=663399 red=ff0000 rosybrown=bc8f8f royalblue=4169e1 saddlebrown=8b4513 "
    "salmon=fa8072 sandybrown=f4a460 seagreen=2e8b57 seashell=fff5ee sienna=a0522d silver=c0c0c0 skyblue=87ceeb "
    "slateblue=6a5acd slategray=708090 slategrey=708090 snow=fffafa springgreen=00ff7f steelblue=4682b4 tan=d2b48c "
    "teal=008080 thistle=d8bfd8 tomato=ff6347 turquoise=40e0d0 violet=ee82ee wheat=f5deb3 white=ffffff "
    "whitesmoke=f5f5f5 yellow=ffff00 yellowgreen=9acd32 "
    # CSS system colours, as rendered in light mode.
    "canvas=ffffff canvastext=000000 field=ffffff fieldtext=000000 buttonface=f0f0f0 buttontext=000000 "
    "buttonborder=767676 graytext=6d6d6d linktext=0000ee visitedtext=551a8b activetext=ff0000 highlight=3390ff "
    "highlighttext=ffffff mark=ffff00 marktext=000000 window=ffffff windowtext=000000 accentcolor=0075ff "
    "accentcolortext=ffffff selecteditem=3390ff selecteditemtext=ffffff"
)
_NAMED_COLORS: dict[str, tuple[int, int, int]] = {
    k: (int(v[0:2], 16), int(v[2:4], 16), int(v[4:6], 16))
    for k, v in (item.split("=") for item in _NAMED_HEX.split())
}
_WHITE = (255.0, 255.0, 255.0)
_BLACK = (0.0, 0.0, 0.0)
Rgba = tuple  # (r, g, b, alpha) floats
_SKIP = "skip"  # a colour value that sets nothing (inherit, currentcolor, invalid): keeps the inherited one
# Keywords that leave the inherited colour (for ``color``) in place.
_COLOR_KEYWORDS = frozenset(("inherit", "initial", "unset", "revert", "revert-layer", "currentcolor", "auto", "none"))


def _resolve_vars(value: str, variables: dict[str, str]) -> str:
    for _ in range(3):  # nested var() a few levels deep
        if "var(" not in value:
            break
        value = _VAR_RE.sub(lambda m: variables.get(m.group(1).lower(), (m.group(2) or "").strip()), value)
    return value


def _parse_style(style: str, variables: dict[str, str] | None = None,
                 important: set[str] | None = None) -> dict[str, str]:
    """Declarations of a style attribute or rule body. ``important`` receives the properties
    declared ``!important``."""
    out: dict[str, str] = {}
    for decl in style[:4000].split(";"):
        if ":" not in decl:
            continue
        k, v = decl.split(":", 1)
        k = k.strip().lower()
        v = v.strip().lower()
        is_important = "!important" in v or "! important" in v
        v = v.replace("! important", "!important").replace("!important", "").strip()
        if not k:
            continue
        if k.startswith("--"):
            if variables is not None:
                variables.setdefault(k, v)
            continue
        if variables and "var(" in v:
            v = _resolve_vars(v, variables)
        out[k] = v
        if important is not None:
            if is_important:
                important.add(k)
            else:
                important.discard(k)
    return out


def _alpha(s: str | None) -> float:
    if s is None or s == "none":
        return 1.0
    try:
        return float(s[:-1]) / 100 if s.endswith("%") else float(s)
    except ValueError:
        return 1.0


def _hsl_to_rgb(h: float, s: float, l: float) -> tuple[float, float, float]:
    import colorsys
    r, g, b = colorsys.hls_to_rgb((h % 360) / 360, min(1.0, max(0.0, l / 100)), min(1.0, max(0.0, s / 100)))
    return r * 255, g * 255, b * 255


_FUNC_COLOR_RE = re.compile(r"(rgba?|hsla?|hwb|lab|lch|oklab|oklch|color)\(([^()]{0,200})\)")
_NUMBER_RE = re.compile(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?")
_ANGLE_UNITS = {"deg": 1.0, "rad": 57.29577951308232, "grad": 0.9, "turn": 360.0, "": 1.0}


class _BadColor(ValueError):
    pass


def _num(tok: str, pct_scale: float = 1.0) -> float:
    """A number or percentage token (``none`` is 0). ``pct_scale`` is the value of 100 %."""
    if tok == "none":
        return 0.0
    if tok.endswith("%"):
        m = _NUMBER_RE.fullmatch(tok[:-1])
        if not m:
            raise _BadColor(tok)
        return float(tok[:-1]) / 100 * pct_scale
    if not _NUMBER_RE.fullmatch(tok):
        raise _BadColor(tok)
    return float(tok)


def _angle(tok: str) -> float:
    if tok == "none":
        return 0.0
    m = _NUMBER_RE.match(tok)
    if not m or tok[m.end():] not in _ANGLE_UNITS:
        raise _BadColor(tok)
    return float(m.group()) * _ANGLE_UNITS[tok[m.end():]]


def _encode_srgb(c: float) -> float:
    c = min(1.0, max(0.0, c))
    return 12.92 * c if c <= 0.0031308 else 1.055 * c ** (1 / 2.4) - 0.055


def _linear_to_rgb(r: float, g: float, b: float) -> tuple[float, float, float]:
    return _encode_srgb(r) * 255, _encode_srgb(g) * 255, _encode_srgb(b) * 255


def _xyz_to_rgb(x: float, y: float, z: float, d50: bool) -> tuple[float, float, float]:
    if d50:  # Bradford-adapted XYZ D50 -> linear sRGB
        m = ((3.1338561, -1.6168667, -0.4906146), (-0.9787684, 1.9161415, 0.0334540),
             (0.0719453, -0.2289914, 1.4052427))
    else:
        m = ((3.2409699, -1.5373832, -0.4986108), (-0.9692436, 1.8759675, 0.0415551),
             (0.0556301, -0.2039770, 1.0569715))
    return _linear_to_rgb(*(row[0] * x + row[1] * y + row[2] * z for row in m))


def _lab_to_rgb(L: float, a: float, b: float) -> tuple[float, float, float]:
    eps, kappa = 216 / 24389, 24389 / 27
    fy = (L + 16) / 116
    fx, fz = fy + a / 500, fy - b / 200

    def finv(t: float) -> float:
        return t ** 3 if t ** 3 > eps else (116 * t - 16) / kappa
    y = fy ** 3 if L > kappa * eps else L / kappa
    return _xyz_to_rgb(0.96422 * finv(fx), y, 0.82521 * finv(fz), d50=True)


def _oklab_to_rgb(L: float, a: float, b: float) -> tuple[float, float, float]:
    l_ = (L + 0.3963377774 * a + 0.2158037573 * b) ** 3
    m_ = (L - 0.1055613458 * a - 0.0638541728 * b) ** 3
    s_ = (L - 0.0894841775 * a - 1.2914855480 * b) ** 3
    return _linear_to_rgb(4.0767416621 * l_ - 3.3077115913 * m_ + 0.2309699292 * s_,
                          -1.2684380046 * l_ + 2.6097574011 * m_ - 0.3413193965 * s_,
                          -0.0041960863 * l_ - 0.7034186147 * m_ + 1.7076147010 * s_)


def _polar(c: float, h: float) -> tuple[float, float]:
    import math
    return c * math.cos(math.radians(h)), c * math.sin(math.radians(h))


def _parse_function_color(name: str, args: str) -> Rgba:
    """CSS colour functions (CSS Color 3 and 4). Raises ``_BadColor`` when not understood."""
    main, _, alpha_part = args.replace(",", " ").partition("/")
    toks = main.split()
    alpha_toks = alpha_part.split()
    if len(alpha_toks) > 1:
        raise _BadColor(args)
    space = ""
    if name == "color":
        if not toks:
            raise _BadColor(args)
        space, toks = toks[0], toks[1:]
    elif name in ("rgb", "rgba", "hsl", "hsla") and len(toks) == 4 and not alpha_toks:
        alpha_toks = [toks.pop()]  # legacy comma syntax with alpha
    if len(toks) != 3:
        raise _BadColor(args)
    alpha = _alpha(alpha_toks[0]) if alpha_toks else 1.0
    if alpha_toks:
        _num(alpha_toks[0], 1.0)  # validate
    t0, t1, t2 = toks
    if name in ("rgb", "rgba"):
        rgb = tuple(min(255.0, max(0.0, _num(t, 255.0))) for t in toks)
    elif name in ("hsl", "hsla"):
        rgb = _hsl_to_rgb(_angle(t0), _num(t1, 100.0), _num(t2, 100.0))
    elif name == "hwb":
        h, w, bl = _angle(t0), _num(t1, 100.0) / 100, _num(t2, 100.0) / 100
        w, bl = max(0.0, w), max(0.0, bl)
        if w + bl >= 1:
            gray = w / (w + bl) * 255
            rgb = (gray, gray, gray)
        else:
            base = _hsl_to_rgb(h, 100.0, 50.0)
            rgb = tuple(c * (1 - w - bl) + w * 255 for c in base)
    elif name == "lab":
        rgb = _lab_to_rgb(_num(t0, 100.0), _num(t1, 125.0), _num(t2, 125.0))
    elif name == "lch":
        a, b = _polar(_num(t1, 150.0), _angle(t2))
        rgb = _lab_to_rgb(_num(t0, 100.0), a, b)
    elif name == "oklab":
        rgb = _oklab_to_rgb(_num(t0, 1.0), _num(t1, 0.4), _num(t2, 0.4))
    elif name == "oklch":
        a, b = _polar(_num(t1, 0.4), _angle(t2))
        rgb = _oklab_to_rgb(_num(t0, 1.0), a, b)
    else:  # color(<space> c1 c2 c3)
        c = [_num(t, 1.0) for t in toks]
        if space in ("srgb", "display-p3", "a98-rgb", "prophoto-rgb", "rec2020"):
            rgb = tuple(min(1.0, max(0.0, v)) * 255 for v in c)  # wide-gamut spaces read as sRGB (close enough)
        elif space == "srgb-linear":
            rgb = _linear_to_rgb(*c)
        elif space in ("xyz", "xyz-d65"):
            rgb = _xyz_to_rgb(*c, d50=False)
        elif space == "xyz-d50":
            rgb = _xyz_to_rgb(*c, d50=True)
        else:
            raise _BadColor(space)
    r, g, b = (min(255.0, max(0.0, float(x))) for x in rgb)
    return (r, g, b, min(1.0, max(0.0, alpha)))


def _parse_color(value: str | None) -> Rgba | None:
    """(r, g, b, alpha) of a CSS colour value, or ``None`` when not understood."""
    c = _color_candidate(value)
    return c if isinstance(c, tuple) else None


def _color_candidate(value: str | None):
    """What a colour value does, conservatively:

    - ``(r, g, b, alpha)``: a colour that was understood;
    - ``_SKIP``: nothing (``inherit``, ``currentcolor``, an unknown word or a malformed hex value,
      which a browser ignores);
    - ``None``: a colour function that was not understood (``color-mix()``, relative colours,
      ``calc()`` channels...). It could be anything, white included, so it counts as hiding."""
    if not value:
        return _SKIP
    v = value.strip().lower()
    if not v or v in _COLOR_KEYWORDS:
        return _SKIP
    if v == "transparent":
        return (0.0, 0.0, 0.0, 0.0)
    if v in _NAMED_COLORS:
        r, g, b = _NAMED_COLORS[v]
        return (float(r), float(g), float(b), 1.0)
    if v.startswith("#"):
        h = v[1:].strip()
        if len(h) in (3, 4):
            h = "".join(c * 2 for c in h)
        if len(h) in (6, 8):
            try:
                r, g, b = (int(h[i:i + 2], 16) for i in (0, 2, 4))
                a = int(h[6:8], 16) / 255 if len(h) == 8 else 1.0
            except ValueError:
                return _SKIP
            return (float(r), float(g), float(b), a)
        return _SKIP
    m = _FUNC_COLOR_RE.fullmatch(v)
    if m:
        try:
            return _parse_function_color(m.group(1), m.group(2).strip())
        except (_BadColor, ValueError, OverflowError, ZeroDivisionError):
            return None
    if "(" in v:
        return None  # an unknown function: could be any colour
    return _SKIP


def _background_candidate(decls: dict[str, str]):
    """Like :func:`_color_candidate`, for ``background-color`` / ``background``."""
    v = decls.get("background-color")
    if v:
        if v.strip() == "currentcolor":
            return None  # same as the text colour: could hide it
        return _color_candidate(v)
    v = decls.get("background")
    if not v:
        return _SKIP
    v = v[:500]
    if "currentcolor" in v:
        return None
    for tok in _COLOR_TOKEN_RE.findall(v):
        c = _color_candidate(tok)
        if c is not _SKIP:
            return c
    return _SKIP


def _background_color(decls: dict[str, str]) -> Rgba | None:
    c = _background_candidate(decls)
    return c if isinstance(c, tuple) else None


def _blend(fg: Rgba, bg: tuple[float, float, float]) -> tuple[float, float, float]:
    a = min(1.0, max(0.0, fg[3]))
    return tuple(a * fg[i] + (1 - a) * bg[i] for i in range(3))  # type: ignore[return-value]


def _luminance(rgb: tuple[float, float, float]) -> float:
    def lin(c: float) -> float:
        c /= 255
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = (lin(c) for c in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _contrast(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    la, lb = _luminance(a), _luminance(b)
    hi, lo = max(la, lb), min(la, lb)
    return (hi + 0.05) / (lo + 0.05)


def _tiny_size(value: str) -> bool:
    m = _SIZE_RE.match(value.strip())
    if not m:
        return False
    try:
        n = float(m.group(1))
    except ValueError:
        return False
    unit = m.group(2) or "px"
    if unit in ("px",):
        return n <= 3
    if unit == "pt":
        return n <= 2.5
    if unit in ("em", "rem", "ex", "ch"):
        return n <= 0.2
    if unit == "%":
        return n <= 20
    return n <= 0.2


def _clip_path_hides(value: str) -> bool:
    v = value.replace(" ", "")
    if v.startswith(("circle(0", "ellipse(0", "polygon(0px0px", "polygon(00")):
        return True
    if v.startswith("inset("):
        for m in _NUM_PCT_RE.finditer(value[6:200]):
            try:
                n = float(m.group(1))
            except ValueError:
                continue
            if m.group(2) == "%" and n >= 50:
                return True
    return False


def _style_hides(decls: dict[str, str]) -> bool:
    """Non-colour hiding (colour against the background is handled per text node)."""
    if not decls:
        return False
    if decls.get("display", "").startswith("none"):
        return True
    if decls.get("visibility", "") in ("hidden", "collapse"):
        return True
    if decls.get("mso-hide", "") == "all":
        return True
    op = decls.get("opacity")
    if op is not None and _alpha(op) < 0.1:
        return True
    if "font-size" in decls and _tiny_size(decls["font-size"]):
        return True
    font = decls.get("font")
    if font:
        m = _FONT_SIZE_IN_SHORTHAND_RE.search(font[:200])
        if m and _tiny_size(m.group(1)):
            return True
    zoom = decls.get("zoom")
    if zoom and _tiny_size(zoom.replace("%", "") if not zoom.endswith("%") else zoom):
        return True
    for k in ("height", "max-height", "width", "max-width"):
        if k in decls and _tiny_size(decls[k]) and decls.get("overflow", "") in ("hidden", "clip"):
            return True
    for k in ("left", "top", "text-indent", "margin-left", "margin-top", "right"):
        v = decls.get(k, "")
        m = _SIZE_RE.match(v)
        if m:
            try:
                if float(m.group(1)) <= -500:
                    return True
            except ValueError:
                pass
    if decls.get("clip", "").replace(" ", "") in ("rect(0,0,0,0)", "rect(0000)", "rect(0px,0px,0px,0px)",
                                                   "rect(1px,1px,1px,1px)", "rect(1px1px1px1px)"):
        return True
    if _clip_path_hides(decls.get("clip-path", "")):
        return True
    transform = decls.get("transform", "").replace(" ", "")
    if transform.startswith(("scale(0)", "scale(0,", "scale(0.0", "scalex(0)", "scaley(0)")):
        return True
    return False


def _strip_css_comments(css: str) -> str:
    """Remove ``/* ... */`` in one linear pass (an unclosed comment runs to the end)."""
    if "/*" not in css:
        return css
    out: list[str] = []
    pos = 0
    while True:
        start = css.find("/*", pos)
        if start < 0:
            out.append(css[pos:])
            break
        out.append(css[pos:start])
        end = css.find("*/", start + 2)
        if end < 0:
            break
        out.append(" ")
        pos = end + 2
    return "".join(out)


def _css_rules(css: str) -> list[tuple[str, str]]:
    """``[(selector, declarations)]`` of the innermost rules (``@media`` bodies included), found
    in one pass over the braces. Linear in ``len(css)``."""
    rules: list[tuple[str, str]] = []
    stack: list[list[object]] = []  # [prelude, has_child]
    pos = 0
    for m in _BRACE_RE.finditer(css):
        seg = css[pos:m.start()]
        pos = m.end()
        if m.group() == "{":
            if stack:
                stack[-1][1] = True
            if len(stack) < 32:
                stack.append([seg, False])
            continue
        if not stack:
            continue
        prelude, has_child = stack.pop()
        if not has_child:
            # Text after a ';' in a prelude is a statement at-rule (@import ...;) before the rule.
            sel = str(prelude).rsplit(";", 1)[-1].strip()
            rules.append((sel, seg))
            if len(rules) >= MAX_CSS_RULES:
                break
    return rules


_COMBINATOR_RE = re.compile(r"\s*[>+~]\s*|\s+")
_COMPOUND_PART_RE = re.compile(r"[.#][\w-]{1,100}|\[[^\[\]]{1,200}\]|:{1,2}[\w-]{1,40}(?:\([^()]{0,200}\))?")
_ATTR_NAME_RE = re.compile(r"\[\s*([\w:-]{1,100})")
_TAG_RE = re.compile(r"[a-zA-Z][\w-]{0,40}|\*")
MATCH_BUDGET = 200_000  # precise soupsieve checks (rule x element) per email, all HTML parts
MATCH_SECONDS = 1.0  # and at most this much CPU time on them per email


class HtmlBudget:
    """Per-email budget for hidden-text analysis, shared by all HTML parts of one email.

    - ``checks`` / ``MATCH_SECONDS``: precise selector checks; past them rules over-match (they
      apply on their rightmost compound alone, which only ever adds hiding);
    - ``HTML_ANALYSIS_SECONDS`` of CPU time (this thread) in all: past it the rest of the email's
      HTML is not analysed and its text is put on the hidden side.
    Time is per-thread CPU time, so parallel workers do not eat each other's budget."""

    def __init__(self, total_seconds: float = HTML_ANALYSIS_SECONDS, match_seconds: float = MATCH_SECONDS,
                 checks: int = MATCH_BUDGET) -> None:
        self.total_seconds = total_seconds
        self.match_seconds = match_seconds
        self.checks = checks
        self._start: float | None = None  # the clock starts with the first HTML analysed
        self.cut_short = False  # the last document was cut by the time limit

    def _elapsed(self) -> float:
        now = time.thread_time()
        if self._start is None:
            self._start = now
        return now - self._start

    def expired(self) -> bool:
        return self._elapsed() > self.total_seconds

    def can_check(self) -> bool:
        if self.checks <= 0:
            return False
        if self.checks % 256 == 0 and self._elapsed() > min(self.match_seconds, self.total_seconds):
            self.checks = 0
            return False
        return True


def _matcher(selector: str):
    """A compiled soupsieve selector (without unsupported pseudo-classes if needed), or None."""
    try:
        import soupsieve
    except ImportError:  # pragma: no cover - installed with beautifulsoup4
        return None
    for sel in (selector, _PSEUDO_CLASS_RE.sub("", selector).strip()):
        if not sel:
            return None
        try:
            return soupsieve.compile(sel)
        except Exception:  # noqa: BLE001 - unsupported or invalid selector
            continue
    return None


MAX_CHECKED_RULES_PER_KEY = 48  # rules needing a per-element check; more are merged (over-match)
MAX_KEYS_PER_ELEMENT = 24
MAX_CANDIDATES = 8  # possible text / background colours tracked per element; more = unknown (hidden)

# A colour candidate: (colour, important, certain). colour is Rgba, or None for "not understood".
# certain=False marks a rule applied without being confirmed (over-match): it may only add
# possibilities, never replace the inherited ones, so it can only hide text, never reveal it.


def _add_candidate(seq: list, cand: tuple) -> None:
    if cand in seq:
        return
    if len(seq) >= MAX_CANDIDATES:
        unknown = (None, cand[1], cand[2])
        if unknown not in seq:
            seq.append(unknown)
        return
    seq.append(cand)


class _Effect:
    """What CSS rules do to an element, as far as hidden text is concerned. CSS priority
    (specificity, order, ``!important``, layers, media queries) is deliberately not resolved:
    every colour a matching rule sets is a possible colour, and text is hidden when any possible
    colour pair hides it (conservative)."""

    __slots__ = ("hide", "colors", "bgs")

    def __init__(self, hide: bool = False, colors=None, bgs=None) -> None:
        self.hide = hide
        self.colors: list = list(colors or ())
        self.bgs: list = list(bgs or ())

    def add(self, other: "_Effect", certain: bool = True) -> None:
        self.hide = self.hide or other.hide
        for c in other.colors:
            _add_candidate(self.colors, c if certain else (c[0], c[1], False))
        for c in other.bgs:
            _add_candidate(self.bgs, c if certain else (c[0], c[1], False))


class _Rule:
    __slots__ = ("tag", "classes", "ids", "attrs", "selector", "precise", "effect")

    def __init__(self, tag, classes, ids, attrs, selector, precise, effect) -> None:
        self.tag, self.classes, self.ids, self.attrs = tag, classes, ids, attrs
        self.selector, self.precise, self.effect = selector, precise, effect

    def compound_ok(self, name: str, classes: set[str], ident: str | None, attrs: set[str]) -> bool:
        if self.tag and name != self.tag:
            return False
        if any(c not in classes for c in self.classes):
            return False
        if self.ids and not all(ident == i for i in self.ids):
            return False
        return all(a in attrs for a in self.attrs)


class _CssEngine:
    """``<style>`` rules bucketed by the key of their rightmost compound selector (id, class,
    attribute name, tag or ``*``), as browsers do. Per element, only the rules of its own keys are
    looked at. Cost per element is bounded (MAX_KEYS_PER_ELEMENT x MAX_CHECKED_RULES_PER_KEY), and
    the precise soupsieve check of combinators and pseudo-classes has a per-email budget
    (:class:`HtmlBudget`); past it a rule is applied on its rightmost compound alone. Such an
    unconfirmed rule may only hide text (it adds possibilities), never make it visible again."""

    def __init__(self, css_blocks: list[str], variables: dict[str, str], budget: HtmlBudget) -> None:
        self.merged: dict[tuple[str, str], list[tuple[_Effect, bool]]] = {}
        self.checked: dict[tuple[str, str], list[_Rule]] = {}
        self.budget = budget
        self._matchers: dict[str, object] = {}
        parsed: list[tuple[str, str]] = []
        total = 0
        for css in css_blocks:
            css = _strip_css_comments(css[:MAX_CSS_CHARS])
            total += len(css)
            if total > MAX_CSS_TOTAL_CHARS:
                break
            for sel, body in _css_rules(css):
                for m in _CUSTOM_PROP_RE.finditer(body[:4000]):
                    variables[m.group(1).lower()] = m.group(2).strip().lower()
                parsed.append((sel, body))
            if len(parsed) >= MAX_CSS_RULES:
                break
        for sel_text, body in parsed[:MAX_CSS_RULES]:
            if not sel_text or sel_text.startswith("@") or len(sel_text) > MAX_SELECTOR_CHARS:
                continue
            important: set[str] = set()
            decls = _parse_style(body, variables, important)
            if not (decls.keys() & _RELEVANT_PROPS):
                continue
            effect = _decls_effect(decls, important)
            if effect is None:
                continue
            for sel in sel_text.split(","):
                sel = sel.strip()
                if sel and not _PSEUDO_ELEMENT_RE.search(sel) and not _USER_ACTION_RE.search(sel):
                    self._add(sel, effect)

    @property
    def empty(self) -> bool:
        return not self.merged and not self.checked

    def _merge(self, key: tuple[str, str], effect: _Effect, certain: bool) -> None:
        entries = self.merged.setdefault(key, [])
        for e, c in entries:
            if c == certain:
                e.add(effect)
                return
        e = _Effect()
        e.add(effect)
        entries.append((e, certain))

    def _add(self, sel: str, effect: _Effect) -> None:
        pieces = [p for p in _COMBINATOR_RE.split(sel) if p]
        if not pieces:
            return
        last = pieces[-1]
        m = _TAG_RE.match(last)
        tag = m.group(0).lower() if m else ""
        rest = last[m.end():] if m else last
        parts = _COMPOUND_PART_RE.findall(rest)
        if "".join(parts) != rest:
            # Unreadable compound: applies to every element, unconfirmed (over-match).
            self._merge(("*", ""), effect, False)
            return
        precise = len(pieces) > 1 or any(p.startswith(":") or (p.startswith("[") and "=" in p) for p in parts)
        if tag == "*":
            tag = ""
        classes = tuple(p[1:].lower() for p in parts if p.startswith("."))
        ids = tuple(p[1:].lower() for p in parts if p.startswith("#"))
        attrs = tuple(a.lower() for p in parts if p.startswith("[") for a in _ATTR_NAME_RE.findall(p))
        if ids:
            key = ("id", ids[0])
        elif classes:
            key = ("class", classes[0])
        elif attrs:
            key = ("attr", attrs[0])
        elif tag:
            key = ("tag", tag)
        else:
            key = ("*", "")
        simple = (len(classes) + len(ids) + len(attrs) + (1 if tag else 0)) <= 1
        if simple and not precise:
            self._merge(key, effect, True)
            return
        bucket = self.checked.setdefault(key, [])
        if len(bucket) >= MAX_CHECKED_RULES_PER_KEY:
            self._merge(key, effect, False)  # over-match the overflow, unconfirmed
            return
        bucket.append(_Rule(tag, classes, ids, attrs, sel, precise, effect))

    def _matcher(self, selector: str):
        if selector not in self._matchers:
            self._matchers[selector] = _matcher(selector)
        return self._matchers[selector]

    def effect(self, el) -> _Effect | None:
        if self.empty:
            return None
        attrs_of = getattr(el, "attrs", None) or {}
        name = (el.name or "").lower()
        cls = attrs_of.get("class") or []
        if isinstance(cls, str):
            cls = cls.split()
        classes = {str(c).lower() for c in cls[:MAX_KEYS_PER_ELEMENT]}
        ident = attrs_of.get("id")
        ident = ident.lower() if isinstance(ident, str) else None
        attr_names = {str(a).lower() for a in list(attrs_of)[:MAX_KEYS_PER_ELEMENT]}
        keys: list[tuple[str, str]] = [("*", ""), ("tag", name)]
        if ident:
            keys.append(("id", ident))
        keys += [("class", c) for c in classes] + [("attr", a) for a in attr_names]
        out: _Effect | None = None
        for key in keys[:MAX_KEYS_PER_ELEMENT + 3]:
            for merged, certain in self.merged.get(key, ()):
                out = out or _Effect()
                out.add(merged, certain)
            for rule in self.checked.get(key, ()):
                if not rule.compound_ok(name, classes, ident, attr_names):
                    continue
                certain = True
                if rule.precise:
                    certain = False
                    if self.budget.can_check():
                        matcher = self._matcher(rule.selector)
                        if matcher is not None:
                            self.budget.checks -= 1
                            try:
                                if not matcher.match(el):
                                    continue
                                certain = True
                            except Exception:  # noqa: BLE001 - keep the over-match
                                pass
                out = out or _Effect()
                out.add(rule.effect, certain)
        return out


def _colour_decls(decls: dict[str, str], important: set[str]):
    """(text colour candidates, background candidates) a declaration block sets, as
    ``(colour, important, certain)`` triples."""
    colors: list = []
    for k in ("-webkit-text-fill-color", "color"):
        if k in decls:
            c = _color_candidate(decls[k])
            if c is not _SKIP:
                _add_candidate(colors, (c, k in important, True))
    bgs: list = []
    bg = _background_candidate(decls)
    if bg is not _SKIP:
        imp = "background-color" in important if "background-color" in decls else "background" in important
        _add_candidate(bgs, (bg, imp, True))
    return colors, bgs


def _decls_effect(decls: dict[str, str], important: set[str]) -> _Effect | None:
    hide = _style_hides(decls)
    colors, bgs = _colour_decls(decls, important)
    if not hide and not colors and not bgs:
        return None
    return _Effect(hide, colors, bgs)


_INLINE_BLOB_RE = re.compile(r"data:[^\s\"'()<>]{%d,}" % MIN_INLINE_BLOB_CHARS, re.I)
_BARE_BLOB_RE = re.compile(r"(?<![A-Za-z0-9+/=])[A-Za-z0-9+/=]{%d,}" % MIN_BARE_BLOB_CHARS)


def strip_inline_blobs(html: str) -> str:
    """Drop inline ``data:`` URIs and long bare base64-like runs (inline images, fonts): they carry
    no readable text but count toward the HTML size caps. Linear in ``len(html)``."""
    if not html:
        return html
    if "data:" in html or "DATA:" in html or "Data:" in html:
        html = _INLINE_BLOB_RE.sub("data:,", html)
    if len(html) >= MIN_BARE_BLOB_CHARS:
        html = _BARE_BLOB_RE.sub(" ", html)
    return html


def split_html(html: str) -> tuple[str, str]:
    """Return (visible_text, hidden_text) of an HTML document. Never raises.

    Zero-width and other invisible characters are removed from both (see
    :func:`agent.normalize.strip_invisible`); :func:`split_html_ex` also says whether some were
    present."""
    vis, hid, _ = split_html_ex(html)
    return vis, hid


def split_html_ex(html: str, budget: HtmlBudget | None = None) -> tuple[str, str, bool]:
    """(visible_text, hidden_text, had_invisible_chars). Never raises.

    ``budget`` is the email's shared :class:`HtmlBudget` (a fresh one when not given)."""
    if not html:
        return "", "", False
    html = strip_inline_blobs(html)[:MAX_HTML_CHARS]
    budget = budget or HtmlBudget()
    budget.cut_short = False
    try:
        return _split_html(html, budget)
    except Exception:  # noqa: BLE001 - a pathological document: keep its text on the hidden side
        text = _strip_tags(html)
        return "", _tidy(text), has_invisible(text)


def _strip_tags(html: str) -> str:
    return re.sub(r"<[^<>]{0,2000}>", " ", html)


def _split_html(html: str, budget: HtmlBudget) -> tuple[str, str, bool]:
    try:
        from bs4 import BeautifulSoup, Comment, NavigableString, Tag
        from bs4.element import Declaration, Doctype, ProcessingInstruction
    except ImportError:  # pragma: no cover - bs4 is a runtime dependency
        text = _strip_tags(html)
        return "", _tidy(text), has_invisible(text)
    try:
        soup = BeautifulSoup(html, "html.parser")
    except Exception:  # noqa: BLE001
        text = _strip_tags(html)
        return "", _tidy(text), has_invisible(text)

    hidden_parts: list[str] = []
    css_blocks: list[str] = []
    for st in soup.find_all("style"):
        css = st.get_text() or ""
        css_blocks.append(css)
        # CSS-generated text (content: "...") is not in the DOM text; keep it for the checks.
        for m in _CSS_CONTENT_RE.finditer(css[:MAX_CSS_CHARS]):
            hidden_parts.append(m.group(2))
    for meta in soup.find_all("meta"):
        content = meta.get("content")
        if isinstance(content, str) and content.strip() and meta.get("name"):
            hidden_parts.append(content)
    variables: dict[str, str] = {}
    engine = _CssEngine(css_blocks, variables, budget)

    visible_parts: list[str] = []
    # Context: (possible text colours, possible opaque backgrounds).
    default_ctx = (((0.0, 0.0, 0.0, 1.0),), (_WHITE,))
    # Iterative DFS: (node, hidden, ctx) entries; "\n" sentinels close block elements.
    stack: list[object] = [(soup, False, default_ctx)]
    steps = 0
    out_of_time = False
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            visible_parts.append(item)
            continue
        node, hidden, ctx = item  # type: ignore[misc]
        steps += 1
        if not out_of_time and steps % 512 == 0 and budget.expired():
            out_of_time = True  # the rest is not analysed: hidden side (conservative)
            budget.cut_short = True
        if out_of_time:
            hidden = True
        if isinstance(node, Comment):
            text = str(node).strip()
            if text:
                hidden_parts.append(text)
            continue
        if isinstance(node, NavigableString):
            if isinstance(node, (Doctype, Declaration, ProcessingInstruction)):
                continue
            text = str(node)
            if not text.strip():
                if not hidden:
                    visible_parts.append(" ")
                continue
            if hidden or _low_contrast(ctx):
                hidden_parts.append(text)
                if not hidden:
                    visible_parts.append(" ")
            else:
                visible_parts.append(text)
            continue
        if not isinstance(node, Tag):
            continue
        name = (node.name or "").lower()
        if name == "style":
            continue
        important: set[str] = set()
        decls = _inline_decls(node, variables, important)
        effect = engine.effect(node) if not hidden else None
        node_hidden = hidden or name in _NON_RENDERED or _tag_hides(node, decls) or bool(effect and effect.hide)
        child_ctx = ctx if node_hidden else _element_ctx(node, name, decls, important, effect, ctx)
        if name == "input":
            if (str(node.get("type", "")).lower() == "hidden") and node.get("value"):
                hidden_parts.append(str(node.get("value")))
            continue
        if name == "img":
            alt = node.get("alt")
            if isinstance(alt, str) and alt.strip():
                hidden_parts.append(alt)  # not rendered as text, may carry instructions
            continue
        if name in _BLOCK_TAGS and not node_hidden:
            stack.append("\n")
        elif name in _CELL_TAGS and not node_hidden:
            stack.append(" | ")
        children = list(node.children)
        closed_details = name == "details" and not node.has_attr("open")
        summary_seen = False
        entries = []
        for child in children:
            child_hidden = node_hidden
            if closed_details:
                # A closed <details> only shows its first <summary>.
                is_summary = isinstance(child, Tag) and (child.name or "").lower() == "summary" and not summary_seen
                if is_summary:
                    summary_seen = True
                elif not (isinstance(child, NavigableString) and not str(child).strip()):
                    child_hidden = True
            entries.append((child, child_hidden, child_ctx))
        stack.extend(reversed(entries))
        if name in _BLOCK_TAGS and not node_hidden:
            stack.append("\n")
        if node_hidden and name not in _NON_RENDERED:
            hidden_parts.append("\n")

    visible = "".join(visible_parts)
    hidden = "\n".join(hidden_parts)
    flag = has_invisible(visible) or has_invisible(hidden)
    return _tidy(visible), _tidy(hidden), flag


def _inline_decls(node, variables: dict[str, str], important: set[str] | None = None) -> dict[str, str]:
    style = node.get("style")
    if isinstance(style, str) and style:
        return _parse_style(style, dict(variables), important)
    return {}


def _pick(own: list, inline: list, inline_important: bool, attr: list):
    """Possible values of one colour property for an element, or ``None`` when it inherits /
    keeps the parent's. ``own`` holds the rule candidates ``(colour, important, certain)``.

    Clear CSS priority is applied (an inline ``!important`` beats everything, an inline value beats
    non-important rules, any author rule beats a presentational attribute); everything unclear
    (specificity, order, ``!important`` rules against inline values) keeps every option."""
    certain = [c for c, imp, cert in own if cert and imp]
    normal = [c for c, imp, cert in own if cert and not imp]
    if inline and inline_important:
        base = list(inline)
    else:
        base = certain + (list(inline) if inline else normal)
        if not base:
            base = list(attr)
    unconfirmed = [c for c, _imp, cert in own if not cert]
    return (base or None), unconfirmed


def _capped(values: list) -> tuple:
    out: list = []
    for v in values:
        if v is not None:
            v = tuple(round(x, 1) for x in v)
        if v not in out:
            out.append(v)
    if len(out) > MAX_CANDIDATES:
        return (None,)  # too many possibilities: unknown (hidden)
    return tuple(out)


def _element_ctx(node, name: str, decls: dict[str, str], important: set[str], effect: _Effect | None, ctx):
    """Possible text colours and backgrounds inside ``node`` (inline style, CSS rules, then the
    legacy ``color`` / ``bgcolor`` attributes)."""
    colors, bgs = ctx
    inline_colors, inline_bgs = _colour_decls(decls, important)
    rule_colors = effect.colors if effect is not None else []
    rule_bgs = effect.bgs if effect is not None else []

    attr_color: list = []
    if name == "font":
        attr = node.get("color")
        if isinstance(attr, str):
            c = _color_candidate(attr)
            if c is not _SKIP and c is not None:  # a bad attribute value is ignored by browsers
                attr_color = [c]
    base, unconfirmed = _pick(rule_colors, [c for c, _i, _ in inline_colors],
                              any(i for _c, i, _ in inline_colors), attr_color)
    new_colors = list(colors) if base is None else base
    new_colors = _capped(new_colors + unconfirmed)

    attr_bg: list = []
    attr = node.get("bgcolor")
    if isinstance(attr, str):
        c = _color_candidate(attr)
        if c is not _SKIP and c is not None:
            attr_bg = [c]
    base_bg, unconfirmed_bg = _pick(rule_bgs, [c for c, _i, _ in inline_bgs],
                                    any(i for _c, i, _ in inline_bgs), attr_bg)
    if base_bg is None and not unconfirmed_bg:
        return (new_colors, bgs)
    layers = list(base_bg or []) + unconfirmed_bg
    new_bgs: list = [] if base_bg else list(bgs)
    for layer in layers:
        for under in bgs:
            if layer is None or under is None:
                new_bgs.append(None)
            elif layer[3] <= 0:
                new_bgs.append(under)
            else:
                new_bgs.append(_blend(layer, under))
    return (new_colors, _capped(new_bgs))


@functools.lru_cache(maxsize=4096)
def _low_contrast(ctx) -> bool:
    """True when some possible text colour is unreadable on some possible background."""
    colors, bgs = ctx
    for color in colors:
        if color is None or color[3] < 0.1:
            return True
        for bg in bgs:
            if bg is None:
                return True
            if _contrast(_blend(color, bg), bg) < MIN_CONTRAST:
                return True
    return False


def _tag_hides(node, decls: dict[str, str]) -> bool:
    try:
        if node.has_attr("hidden"):
            return True
        if _style_hides(decls):
            return True
        if (node.name or "").lower() == "font":
            size = node.get("size")
            if isinstance(size, str) and size.strip() in ("0", "-7"):
                return True
    except Exception:  # noqa: BLE001
        return False
    return False


_SPACES_RE = re.compile(r"[ \t\u00a0]+")
_BLANKS_RE = re.compile(r"\n\s*\n\s*\n+")


def _tidy(text: str) -> str:
    text = strip_invisible(text)
    lines = [_SPACES_RE.sub(" ", ln).strip(" |") for ln in text.split("\n")]
    text = "\n".join(lines)
    text = _BLANKS_RE.sub("\n\n", text)
    return text.strip()[:MAX_TEXT_CHARS]
