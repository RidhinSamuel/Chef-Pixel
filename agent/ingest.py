"""Email ingestion (ticket T03): every ``INBOX_DIR/<client>/*.eml`` becomes an ``Email``.

Robustness rules: never raise on one email (unreadable files, broken MIME, unknown charsets, bad
base64, huge parts, deeply nested HTML); return an ``Email`` with whatever could be read and a
short note in ``Email.errors``. Nothing here logs personal data.
"""
from __future__ import annotations

import binascii
import codecs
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
MAX_UU_LINES = 400_000  # uuencoded lines decoded per body
MAX_HEADER_CHARS = 2_000

KEPT_HEADERS = ("Subject", "From", "Reply-To", "To", "Cc", "Date", "Return-Path", "Message-ID", "Sender")


# --- Listing ----------------------------------------------------------------------------------

def list_emails(inbox_dir: str | os.PathLike[str]) -> list[tuple[str, str]]:
    """``[(client, path), ...]`` for every ``<inbox>/<client>/*.eml``, sorted by (client, id).

    Any sub-folder is a client (unknown names are still processed). Hidden entries and non-.eml
    files are ignored; the extension check is case-insensitive. A missing inbox gives ``[]``.
    """
    root = Path(inbox_dir)
    out: list[tuple[str, str, str]] = []
    try:
        client_dirs = [d for d in root.iterdir() if d.is_dir() and not d.name.startswith(".")]
    except OSError as exc:
        log.warning("cannot list inbox: %s", type(exc).__name__)
        return []
    for d in client_dirs:
        try:
            entries = list(d.iterdir())
        except OSError as exc:
            log.warning("cannot list client folder %s: %s", d.name, type(exc).__name__)
            continue
        for f in entries:
            if f.name.startswith(".") or f.suffix.lower() != ".eml":
                continue
            try:
                if not f.is_file():
                    continue
            except OSError:
                continue
            out.append((d.name, f.name[: -len(f.suffix)], str(f)))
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
    em = Email(id=email_id, client=client, path=path)
    if canonical_client(client) is None:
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
    counter = {"parts": 0, "unnamed": 0, "html_chars": 0}
    _walk(msg, em, plain, visible, hidden, counter, top=True)
    em.text_body = _cap("\n\n".join(t for t in plain if t.strip()))
    em.html_visible_text = _cap("\n\n".join(t for t in visible if t.strip()))
    em.html_hidden_text = _cap("\n".join(t for t in hidden if t.strip()))


def _walk(msg: Message, em: Email, plain: list[str], visible: list[str], hidden: list[str],
          counter: dict[str, int], top: bool) -> None:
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


def _html_body(text: str, em: Email, counter: dict[str, int]) -> tuple[str, str]:
    """Split one HTML part, within the per-email budget for hidden-text analysis. HTML beyond the
    budget is not analysed: its text goes to the hidden side (it cannot be shown as checked)."""
    left = MAX_HTML_TOTAL_CHARS - counter["html_chars"]
    cut = max(0, min(left, MAX_HTML_CHARS))
    analysed, rest = text[:cut], text[cut:]
    counter["html_chars"] += len(analysed)
    vis, hid = "", ""
    if analysed:
        vis, hid, flag = split_html_ex(analysed)
        if flag:
            em.invisible_chars = True
    if rest:
        _note(em, "HTML beyond the size limit was not analysed for hidden text")
        tail = _tidy(_strip_tags(rest[:MAX_TEXT_CHARS]))
        hid = (hid + "\n" + tail) if hid else tail
    return vis, hid


_UU_BEGIN_RE = re.compile(r"begin(-base64)? [0-7]{3,4} ([^\r\n]{1,255})")


def _plain_body(text: str, em: Email, counter: dict[str, int]) -> str:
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
SELECT_NODE_BUDGET = 3_000_000  # soupsieve node visits per HTML document (selectors x elements)
MIN_CONTRAST = 1.4  # text below this contrast ratio against its background is hidden (WCAG ratio)

_BRACE_RE = re.compile(r"[{}]")
_CSS_CONTENT_RE = re.compile(r"content\s*:\s*(['\"])([^'\"]{1,500})\1")
_VAR_RE = re.compile(r"var\(\s*(--[\w-]{1,100})\s*(?:,\s*([^()]{0,200}))?\)")
_CUSTOM_PROP_RE = re.compile(r"(--[\w-]{1,100})\s*:\s*([^;{}]{0,200})")
_RGB_RE = re.compile(r"rgba?\(\s*([\d.]+%?)\s*[, ]\s*([\d.]+%?)\s*[, ]\s*([\d.]+%?)\s*(?:[,/]\s*([\d.]+%?)\s*)?\)")
_HSL_RE = re.compile(r"hsla?\(\s*([\d.]+)(?:deg)?\s*[, ]\s*([\d.]+)%\s*[, ]\s*([\d.]+)%\s*(?:[,/]\s*([\d.]+%?)\s*)?\)")
_COLOR_TOKEN_RE = re.compile(r"#[0-9a-f]{3,8}\b|rgba?\([^()]{0,80}\)|hsla?\([^()]{0,80}\)|\b[a-z]{3,20}\b")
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

_NAMED_COLORS = {
    "white": (255, 255, 255), "snow": (255, 250, 250), "ivory": (255, 255, 240), "ghostwhite": (248, 248, 255),
    "whitesmoke": (245, 245, 245), "floralwhite": (255, 250, 240), "seashell": (255, 245, 238),
    "mintcream": (245, 255, 250), "azure": (240, 255, 255), "aliceblue": (240, 248, 255),
    "honeydew": (240, 255, 240), "lavenderblush": (255, 240, 245), "linen": (250, 240, 230),
    "oldlace": (253, 245, 230), "cornsilk": (255, 248, 220), "beige": (245, 245, 220),
    "lightyellow": (255, 255, 224), "lightcyan": (224, 255, 255), "lavender": (230, 230, 250),
    "gainsboro": (220, 220, 220), "lightgray": (211, 211, 211), "lightgrey": (211, 211, 211),
    "silver": (192, 192, 192), "darkgray": (169, 169, 169), "darkgrey": (169, 169, 169),
    "gray": (128, 128, 128), "grey": (128, 128, 128), "dimgray": (105, 105, 105), "dimgrey": (105, 105, 105),
    "black": (0, 0, 0), "red": (255, 0, 0), "maroon": (128, 0, 0), "darkred": (139, 0, 0),
    "green": (0, 128, 0), "darkgreen": (0, 100, 0), "lime": (0, 255, 0), "olive": (128, 128, 0),
    "yellow": (255, 255, 0), "navy": (0, 0, 128), "darkblue": (0, 0, 139), "blue": (0, 0, 255),
    "midnightblue": (25, 25, 112), "teal": (0, 128, 128), "aqua": (0, 255, 255), "cyan": (0, 255, 255),
    "purple": (128, 0, 128), "fuchsia": (255, 0, 255), "magenta": (255, 0, 255), "orange": (255, 165, 0),
    "brown": (165, 42, 42), "pink": (255, 192, 203), "darkslategray": (47, 79, 79),
    "darkslategrey": (47, 79, 79), "slategray": (112, 128, 144), "lightslategray": (119, 136, 153),
}
_WHITE = (255.0, 255.0, 255.0)
_BLACK = (0.0, 0.0, 0.0)
Rgba = tuple  # (r, g, b, alpha) floats


def _resolve_vars(value: str, variables: dict[str, str]) -> str:
    for _ in range(3):  # nested var() a few levels deep
        if "var(" not in value:
            break
        value = _VAR_RE.sub(lambda m: variables.get(m.group(1).lower(), (m.group(2) or "").strip()), value)
    return value


def _parse_style(style: str, variables: dict[str, str] | None = None) -> dict[str, str]:
    out: dict[str, str] = {}
    for decl in style[:4000].split(";"):
        if ":" not in decl:
            continue
        k, v = decl.split(":", 1)
        k = k.strip().lower()
        v = v.strip().lower().replace("!important", "").strip()
        if not k:
            continue
        if k.startswith("--"):
            if variables is not None:
                variables.setdefault(k, v)
            continue
        if variables and "var(" in v:
            v = _resolve_vars(v, variables)
        out[k] = v
    return out


def _alpha(s: str | None) -> float:
    if s is None:
        return 1.0
    try:
        return float(s[:-1]) / 100 if s.endswith("%") else float(s)
    except ValueError:
        return 1.0


def _channel(s: str) -> float:
    try:
        v = float(s[:-1]) * 2.55 if s.endswith("%") else float(s)
    except ValueError:
        return 0.0
    return min(255.0, max(0.0, v))


def _hsl_to_rgb(h: float, s: float, l: float) -> tuple[float, float, float]:
    import colorsys
    r, g, b = colorsys.hls_to_rgb((h % 360) / 360, min(1.0, l / 100), min(1.0, s / 100))
    return r * 255, g * 255, b * 255


def _parse_color(value: str | None) -> Rgba | None:
    """(r, g, b, alpha) of a CSS colour value, or ``None`` when unknown (inherit, gradients...)."""
    if not value:
        return None
    v = value.strip().lower()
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
                return None
            return (float(r), float(g), float(b), a)
        return None
    m = _RGB_RE.match(v)
    if m:
        return (_channel(m.group(1)), _channel(m.group(2)), _channel(m.group(3)), _alpha(m.group(4)))
    m = _HSL_RE.match(v)
    if m:
        try:
            r, g, b = _hsl_to_rgb(float(m.group(1)), float(m.group(2)), float(m.group(3)))
        except ValueError:
            return None
        return (r, g, b, _alpha(m.group(4)))
    return None


def _background_color(decls: dict[str, str]) -> Rgba | None:
    v = decls.get("background-color")
    if v:
        return _parse_color(v)
    v = decls.get("background")
    if not v:
        return None
    for tok in _COLOR_TOKEN_RE.findall(v[:500]):
        c = _parse_color(tok)
        if c is not None:
            return c
    return None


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
MATCH_BUDGET = 200_000  # precise soupsieve checks (rule x element) per HTML document
MATCH_SECONDS = 1.0  # and at most this much time on them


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


class _Effect:
    """What CSS rules do to an element, as far as hidden text is concerned."""

    __slots__ = ("hide", "color", "bg")

    def __init__(self, hide: bool = False, color=None, bg=None) -> None:
        self.hide = hide
        self.color = color  # (rule order, Rgba) or None
        self.bg = bg

    def add(self, other: "_Effect") -> None:
        self.hide = self.hide or other.hide
        if other.color is not None and (self.color is None or other.color[0] >= self.color[0]):
            self.color = other.color
        if other.bg is not None and (self.bg is None or other.bg[0] >= self.bg[0]):
            self.bg = other.bg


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
    the precise soupsieve check of combinators and pseudo-classes has a global budget; past it a
    rule is applied on its rightmost compound alone (over-matching: hiding too much is the safe side
    for hidden-text detection). Specificity is ignored: later rules win."""

    def __init__(self, css_blocks: list[str], variables: dict[str, str]) -> None:
        self.merged: dict[tuple[str, str], _Effect] = {}
        self.checked: dict[tuple[str, str], list[_Rule]] = {}
        self.budget = MATCH_BUDGET
        self.deadline: float | None = None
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
        for order, (sel_text, body) in enumerate(parsed[:MAX_CSS_RULES]):
            if not sel_text or sel_text.startswith("@") or len(sel_text) > MAX_SELECTOR_CHARS:
                continue
            decls = _parse_style(body, variables)
            if not (decls.keys() & _RELEVANT_PROPS):
                continue
            effect = _decls_effect(decls, order)
            if effect is None:
                continue
            for sel in sel_text.split(","):
                sel = sel.strip()
                if sel and not _PSEUDO_ELEMENT_RE.search(sel) and not _USER_ACTION_RE.search(sel):
                    self._add(sel, effect)

    @property
    def empty(self) -> bool:
        return not self.merged and not self.checked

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
            parts, tag = [], ""  # unreadable compound: applies to every element (over-match)
            precise = False
        else:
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
            self.merged.setdefault(key, _Effect()).add(effect)
            return
        bucket = self.checked.setdefault(key, [])
        if len(bucket) >= MAX_CHECKED_RULES_PER_KEY:
            self.merged.setdefault(key, _Effect()).add(effect)  # over-match the overflow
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
            merged = self.merged.get(key)
            if merged is not None:
                out = out or _Effect()
                out.add(merged)
            for rule in self.checked.get(key, ()):
                if not rule.compound_ok(name, classes, ident, attr_names):
                    continue
                if rule.precise and self._can_check():
                    matcher = self._matcher(rule.selector)
                    if matcher is not None:
                        self.budget -= 1
                        try:
                            if not matcher.match(el):
                                continue
                        except Exception:  # noqa: BLE001 - keep the over-match
                            pass
                out = out or _Effect()
                out.add(rule.effect)
        return out

    def _can_check(self) -> bool:
        if self.budget <= 0:
            return False
        if self.deadline is None:
            self.deadline = time.monotonic() + MATCH_SECONDS
        if self.budget % 256 == 0 and time.monotonic() > self.deadline:
            self.budget = 0
            return False
        return True


def _decls_effect(decls: dict[str, str], order: int) -> _Effect | None:
    hide = _style_hides(decls)
    fg = decls.get("-webkit-text-fill-color") or decls.get("color")
    color = _parse_color(fg) if fg else None
    bg = _background_color(decls)
    if not hide and color is None and bg is None:
        return None
    return _Effect(hide, (order, color) if color is not None else None, (order, bg) if bg is not None else None)


def split_html(html: str) -> tuple[str, str]:
    """Return (visible_text, hidden_text) of an HTML document. Never raises.

    Zero-width and other invisible characters are removed from both (see
    :func:`agent.normalize.strip_invisible`); :func:`split_html_ex` also says whether some were
    present."""
    vis, hid, _ = split_html_ex(html)
    return vis, hid


def split_html_ex(html: str) -> tuple[str, str, bool]:
    """(visible_text, hidden_text, had_invisible_chars). Never raises."""
    if not html:
        return "", "", False
    html = html[:MAX_HTML_CHARS]
    try:
        return _split_html(html)
    except Exception:  # noqa: BLE001 - a pathological document: keep its text on the hidden side
        text = _strip_tags(html)
        return "", _tidy(text), has_invisible(text)


def _strip_tags(html: str) -> str:
    return re.sub(r"<[^<>]{0,2000}>", " ", html)


def _split_html(html: str) -> tuple[str, str, bool]:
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
    engine = _CssEngine(css_blocks, variables)

    visible_parts: list[str] = []
    default_ctx = ((0.0, 0.0, 0.0, 1.0), _WHITE)  # (text colour, opaque background)
    # Iterative DFS: (node, hidden, ctx) entries; "\n" sentinels close block elements.
    stack: list[object] = [(soup, False, default_ctx)]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            visible_parts.append(item)
            continue
        node, hidden, ctx = item  # type: ignore[misc]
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
        decls = _inline_decls(node, variables)
        effect = engine.effect(node) if not hidden else None
        node_hidden = hidden or name in _NON_RENDERED or _tag_hides(node, decls) or bool(effect and effect.hide)
        child_ctx = ctx if node_hidden else _element_ctx(node, name, decls, effect, ctx)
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


def _inline_decls(node, variables: dict[str, str]) -> dict[str, str]:
    style = node.get("style")
    if isinstance(style, str) and style:
        return _parse_style(style, dict(variables))
    return {}


def _element_ctx(node, name: str, decls: dict[str, str], effect: _Effect | None, ctx):
    """Text colour and background colour in effect inside ``node`` (inline style, then CSS
    rules, then the legacy ``color`` / ``bgcolor`` attributes)."""
    color, bg = ctx
    fg_value = decls.get("-webkit-text-fill-color") or decls.get("color")
    new_color = _parse_color(fg_value) if fg_value else None
    if new_color is None and effect is not None and effect.color is not None:
        new_color = effect.color[1]
    if new_color is None and name == "font":
        attr = node.get("color")
        new_color = _parse_color(attr) if isinstance(attr, str) else None
    if new_color is not None:
        color = new_color
    new_bg = _background_color(decls)
    if new_bg is None and effect is not None and effect.bg is not None:
        new_bg = effect.bg[1]
    if new_bg is None:
        attr = node.get("bgcolor")
        if isinstance(attr, str):
            new_bg = _parse_color(attr)
    if new_bg is not None and new_bg[3] > 0:
        bg = _blend(new_bg, bg)
    return color, bg


def _low_contrast(ctx) -> bool:
    color, bg = ctx
    if color[3] < 0.1:
        return True
    return _contrast(_blend(color, bg), bg) < MIN_CONTRAST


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
