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
from email import policy
from email.header import decode_header, make_header
from email.message import Message
from email.parser import BytesParser
from email.utils import getaddresses
from pathlib import Path

from .models import Attachment, Email

__all__ = ["list_emails", "parse_email", "parse_email_bytes", "split_html"]

log = logging.getLogger(__name__)

MAX_EMAIL_BYTES = 40 * 1024 * 1024  # an .eml above this is truncated (parsing stays bounded)
MAX_PARTS = 300  # MIME parts walked per email
MAX_ATTACHMENTS = 50
MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024
MAX_TEXT_CHARS = 1_000_000  # per body kind (plain, html visible, html hidden)
MAX_HTML_CHARS = 2_000_000  # html parsed per part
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
    em.errors[:0] = errors
    return em


def parse_email_bytes(raw: bytes, *, email_id: str, client: str, path: str = "") -> Email:
    """Parse raw RFC 822 bytes. Never raises."""
    em = Email(id=email_id, client=client, path=path)
    try:
        msg = BytesParser(policy=policy.default).parsebytes(raw)
    except Exception as exc:  # noqa: BLE001 - the parser is lenient, but never trust it fully
        em.errors.append(f"unparseable email: {type(exc).__name__}")
        em.text_body = _decode_bytes(raw[:MAX_TEXT_CHARS], None)
        return em
    try:
        _fill(em, msg)
    except Exception as exc:  # noqa: BLE001
        em.errors.append(f"partial parse: {type(exc).__name__}")
    return em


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
    counter = {"parts": 0, "unnamed": 0}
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
            em.errors.append("too many MIME parts, the rest was ignored")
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

        is_body = ctype in ("text/plain", "text/html") and not filename and disposition != "attachment"
        if is_body:
            data = _payload_bytes(part, em)
            text = _decode_bytes(data, _charset(part))
            if ctype == "text/plain":
                plain.append(text)
            else:
                vis, hid = split_html(text)
                visible.append(vis)
                hidden.append(hid)
            continue

        if len(em.attachments) >= MAX_ATTACHMENTS:
            em.errors.append("too many attachments, the rest was ignored")
            continue
        data = _payload_bytes(part, em)
        if len(data) > MAX_ATTACHMENT_BYTES:
            em.errors.append("attachment larger than the size limit, truncated")
            data = data[:MAX_ATTACHMENT_BYTES]
        if not filename:
            counter["unnamed"] += 1
            filename = f"part-{counter['unnamed']}{_guess_ext(ctype)}"
        em.attachments.append(Attachment(filename=filename, content_type=ctype, data=data))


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
        em.errors.append("a part could not be decoded, raw content kept")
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

_BLOCK_TAGS = frozenset(
    "address article aside blockquote br dd div dl dt fieldset figcaption figure footer form h1 h2 "
    "h3 h4 h5 h6 header hr li main nav ol p pre section table tbody thead tfoot tr ul".split()
)
_CELL_TAGS = frozenset(("td", "th"))
# Never rendered as text; their text goes to the hidden side (attackers hide instructions there).
_NON_RENDERED = frozenset(("script", "noscript", "template", "title", "textarea", "head", "object", "iframe"))
_NAMED_WHITE = frozenset(
    "white snow ivory ghostwhite whitesmoke floralwhite seashell mintcream azure aliceblue "
    "honeydew lavenderblush linen oldlace cornsilk beige".split()
)
_CSS_RULE_RE = re.compile(r"([^{}]{1,500})\{([^{}]{0,2000})\}")
_CSS_CONTENT_RE = re.compile(r"content\s*:\s*(['\"])([^'\"]{1,500})\1")
_CSS_COMMENT_RE = re.compile(r"/\*.{0,5000}?\*/", re.S)
_RGB_RE = re.compile(r"rgba?\(\s*([\d.]+%?)\s*[, ]\s*([\d.]+%?)\s*[, ]\s*([\d.]+%?)\s*(?:[,/]\s*([\d.]+%?)\s*)?\)")
_HSL_RE = re.compile(r"hsla?\(\s*([\d.]+)(?:deg)?\s*[, ]\s*([\d.]+)%\s*[, ]\s*([\d.]+)%\s*(?:[,/]\s*([\d.]+%?)\s*)?\)")
_SIZE_RE = re.compile(r"^(-?[\d.]+)\s*(px|pt|em|rem|%|vw|vh)?$")


def _parse_style(style: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for decl in style[:4000].split(";"):
        if ":" not in decl:
            continue
        k, v = decl.split(":", 1)
        k = k.strip().lower()
        v = v.strip().lower().replace("!important", "").strip()
        if k:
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
        return float(s[:-1]) * 2.55 if s.endswith("%") else float(s)
    except ValueError:
        return 0.0


def _is_invisible_color(value: str) -> bool:
    """White or near-white (all channels >= 240), transparent, or fully transparent rgba/hsla."""
    v = value.strip().lower()
    if not v:
        return False
    if v in _NAMED_WHITE or v == "transparent":
        return True
    if v.startswith("#"):
        h = v[1:]
        if len(h) in (3, 4):
            h = "".join(c * 2 for c in h)
        if len(h) in (6, 8):
            try:
                r, g, b = (int(h[i:i + 2], 16) for i in (0, 2, 4))
            except ValueError:
                return False
            if len(h) == 8 and int(h[6:8], 16) < 26:
                return True
            return min(r, g, b) >= 240
        return False
    m = _RGB_RE.match(v)
    if m:
        if _alpha(m.group(4)) < 0.1:
            return True
        return min(_channel(m.group(i)) for i in (1, 2, 3)) >= 240
    m = _HSL_RE.match(v)
    if m:
        if _alpha(m.group(4)) < 0.1:
            return True
        return float(m.group(3)) >= 94
    return False


def _tiny_size(value: str) -> bool:
    m = _SIZE_RE.match(value.strip())
    if not m:
        return False
    try:
        n = float(m.group(1))
    except ValueError:
        return False
    unit = m.group(2) or "px"
    if unit in ("px", "pt"):
        return n <= 1.5
    if unit in ("em", "rem"):
        return n <= 0.1
    if unit == "%":
        return n <= 10
    return n <= 0.2


def _style_hides(decls: dict[str, str]) -> bool:
    if decls.get("display", "").startswith("none"):
        return True
    if decls.get("visibility", "") in ("hidden", "collapse"):
        return True
    op = decls.get("opacity")
    if op is not None and _alpha(op) < 0.1:
        return True
    if "font-size" in decls and _tiny_size(decls["font-size"]):
        return True
    color = decls.get("color")
    if color:
        if _is_invisible_color(color):
            return True
        bg = decls.get("background-color") or decls.get("background")
        if bg and bg.split()[0] == color.split()[0]:
            return True  # text the same colour as its background
    for k in ("height", "max-height", "width", "max-width"):
        if k in decls and _tiny_size(decls[k]) and decls.get("overflow", "") in ("hidden", "clip"):
            return True
    for k in ("left", "top", "text-indent", "margin-left", "right"):
        v = decls.get(k, "")
        m = _SIZE_RE.match(v)
        if m:
            try:
                if float(m.group(1)) <= -500:
                    return True
            except ValueError:
                pass
    if decls.get("clip", "").replace(" ", "") in ("rect(0,0,0,0)", "rect(0000)", "rect(0px,0px,0px,0px)"):
        return True
    if decls.get("clip-path", "").startswith("inset(50%") or decls.get("transform", "").startswith("scale(0"):
        return True
    return False


def _css_hidden_selectors(css: str) -> tuple[set[str], set[str], set[str]]:
    """Classes, ids and tag names that a ``<style>`` block hides (simple selectors only)."""
    classes: set[str] = set()
    ids: set[str] = set()
    tags: set[str] = set()
    css = _CSS_COMMENT_RE.sub(" ", css[:200_000])
    for m in _CSS_RULE_RE.finditer(css):
        if not _style_hides(_parse_style(m.group(2))):
            continue
        for sel in m.group(1).split(","):
            sel = sel.strip().split()[-1] if sel.strip() else ""
            if not sel:
                continue
            for cls in re.findall(r"\.([\w-]{1,100})", sel):
                classes.add(cls.lower())
            for ident in re.findall(r"#([\w-]{1,100})", sel):
                ids.add(ident.lower())
            tag = re.match(r"^([a-z][a-z0-9]{0,15})$", sel.lower())
            if tag:
                tags.add(tag.group(1))
    return classes, ids, tags


def split_html(html: str) -> tuple[str, str]:
    """Return (visible_text, hidden_text) of an HTML document. Never raises."""
    if not html:
        return "", ""
    html = html[:MAX_HTML_CHARS]
    try:
        from bs4 import BeautifulSoup, Comment, NavigableString, Tag
        from bs4.element import Declaration, Doctype, ProcessingInstruction
    except ImportError:  # pragma: no cover - bs4 is a runtime dependency
        return re.sub(r"<[^>]{0,2000}>", " ", html), ""
    try:
        soup = BeautifulSoup(html, "html.parser")
    except Exception:  # noqa: BLE001
        return re.sub(r"<[^>]{0,2000}>", " ", html), ""

    hidden_parts: list[str] = []
    classes: set[str] = set()
    ids: set[str] = set()
    tags: set[str] = set()
    for st in soup.find_all("style"):
        css = st.get_text() or ""
        c, i, t = _css_hidden_selectors(css)
        classes |= c
        ids |= i
        tags |= t
        # CSS-generated text (content: "...") is not in the DOM text; keep it for the checks.
        for m in _CSS_CONTENT_RE.finditer(css[:200_000]):
            hidden_parts.append(m.group(2))
    for meta in soup.find_all("meta"):
        content = meta.get("content")
        if isinstance(content, str) and content.strip() and meta.get("name"):
            hidden_parts.append(content)

    visible_parts: list[str] = []
    # Iterative DFS: (node, hidden) entries; "\n" sentinels close block elements.
    stack: list[object] = [(soup, False)]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            visible_parts.append(item)
            continue
        node, hidden = item  # type: ignore[misc]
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
            (hidden_parts if hidden else visible_parts).append(text)
            continue
        if not isinstance(node, Tag):
            continue
        name = (node.name or "").lower()
        if name == "style":
            continue
        node_hidden = hidden or name in _NON_RENDERED or name in tags or _tag_hides(node, classes, ids)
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
        for child in reversed(children):
            stack.append((child, node_hidden))
        if name in _BLOCK_TAGS and not node_hidden:
            stack.append("\n")
        if node_hidden and name not in _NON_RENDERED:
            hidden_parts.append("\n")

    return _tidy("".join(visible_parts)), _tidy("\n".join(p for p in hidden_parts))


def _tag_hides(node, classes: set[str], ids: set[str]) -> bool:
    try:
        if node.has_attr("hidden"):
            return True
        style = node.get("style")
        if isinstance(style, str) and style and _style_hides(_parse_style(style)):
            return True
        if (node.name or "").lower() == "font":
            color = node.get("color")
            if isinstance(color, str) and _is_invisible_color(color):
                return True
            size = node.get("size")
            if isinstance(size, str) and size.strip() in ("0", "-7"):
                return True
        if classes:
            cls = node.get("class") or []
            if isinstance(cls, str):
                cls = cls.split()
            if any(c.lower() in classes for c in cls):
                return True
        if ids:
            ident = node.get("id")
            if isinstance(ident, str) and ident.lower() in ids:
                return True
    except Exception:  # noqa: BLE001
        return False
    return False


_SPACES_RE = re.compile(r"[ \t\u00a0]+")
_BLANKS_RE = re.compile(r"\n\s*\n\s*\n+")


def _tidy(text: str) -> str:
    lines = [_SPACES_RE.sub(" ", ln).strip(" |") for ln in text.split("\n")]
    text = "\n".join(lines)
    text = _BLANKS_RE.sub("\n\n", text)
    return text.strip()[:MAX_TEXT_CHARS]
