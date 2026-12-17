"""Document text extraction (ARCHITECTURE sections 3.5 and 12, ticket T04).

Turns the email body and every attachment into :class:`Document` objects, entirely locally: PDF
bytes and images never leave this module except as text.

- PDF: the text layer with layout preserved (``pdfplumber``), table rows appended in a
  ``" | "``-joined form, hidden text (invisible render mode, white or background-coloured fill, tiny
  or squeezed glyphs, text outside the page) kept apart in ``hidden_text``, document properties and
  XMP in ``metadata``. Pages with (almost) no text layer are rendered and OCR'd (tesseract,
  ``fra+eng``); pages with text are never OCR'd (OCR would hide the hidden-text attack signal).
- Images (PNG, JPEG, TIFF, GIF, BMP, WebP): OCR.
- Text-like attachments (``.txt``, ``.csv``, ``.html``, ``.xml``, ``.json``...): read as text.
- Office files and anything else: ignored with a note.
- Broken or encrypted PDFs: ``error`` set, never an exception.

The file type is recognised from the bytes first (a PDF named ``notes.txt`` is still a PDF).
Zero-width / invisible characters are removed from every extracted string;
``ExtractedDocument.invisible_chars`` records that some were present.

Bounds: at most ``MAX_PDF_PAGES`` pages read and ``MAX_OCR_PAGES`` pages OCR'd per document, a per
document time budget, page content streams and embedded images checked for decompression bombs
before they are decoded, image pixel caps (``PIL.Image.MAX_IMAGE_PIXELS``), at most
``OCR_CONCURRENCY`` OCR runs at once in the process. PDFs and images are read in memory-limited
child processes with a wall-clock limit (ARCHITECTURE 7c, see "Process isolation" below). Nothing
here logs document content.
"""
from __future__ import annotations

import codecs
import html as html_lib
import io
import logging
import math
import os
import re
import threading
import time
import zlib
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from .models import Attachment, Document, Email
from .normalize import has_invisible, strip_invisible

# tesseract uses OpenMP; with several OCR runs at once, extra threads only oversubscribe the CPUs
# (measured: 10x slower under load). The Dockerfile sets this too; children inherit it.
os.environ.setdefault("OMP_THREAD_LIMIT", "1")

__all__ = [
    "ExtractedDocument",
    "extract_documents",
    "extract_attachment",
    "extract_pdf",
    "extract_image",
    "body_document",
    "MAX_PDF_PAGES",
    "MAX_OCR_PAGES",
    "DOC_TIME_BUDGET",
]

log = logging.getLogger(__name__)

# --- Limits -----------------------------------------------------------------------------------
MAX_PDF_PAGES = 30  # pages whose text layer is read
MAX_OCR_PAGES = 10  # pages (or image frames) OCR'd per document (ticket T04)
DOC_TIME_BUDGET = 75.0  # seconds per document; past it the rest is skipped and ``error`` is set
MIN_PAGE_TEXT_CHARS = 20  # fewer visible non-space characters: the page is OCR'd
MIN_FONT_SIZE = 2.0  # glyphs smaller than this (pt) are hidden text
MAX_TEXT_CHARS = 500_000  # per document and per kind (visible / hidden)
MAX_META_VALUE = 4_000
MAX_META_KEYS = 60
MAX_PAGE_STREAM_BYTES = 16 * 1024 * 1024  # decoded content bytes per page (forms drawn included)
MAX_DOC_STREAM_BYTES = 48 * 1024 * 1024  # the same, for the whole document
MAX_XMP_BYTES = 512 * 1024
MAX_RECTS_FOR_BACKGROUND = 3_000
MAX_CHARS_PER_PAGE = 200_000
MAX_EMBEDDED_IMAGE_PIXELS = 60_000_000  # an image this large inside a PDF is not rendered
MAX_IMAGE_PIXELS = 40_000_000  # image attachments above this are not decoded
OCR_MAX_PIXELS = 12_000_000  # images are scaled down to this before OCR (300 dpi A4 is 8.7 M)
OCR_DPI = 300
OCR_TIMEOUT = 40  # seconds per tesseract run
OCR_CONCURRENCY = 2  # tesseract runs at once in the process (2 CPUs, memory)
OCR_GOOD_CONFIDENCE = 95.0  # stop trying preprocessing variants at this mean word confidence
MAX_FORM_FIELDS = 200
MAX_ANNOTATIONS = 200

_OCR_SEMAPHORE = threading.BoundedSemaphore(OCR_CONCURRENCY)
# pdfium (pypdfium2) is not thread-safe: every use of it in the process goes through this lock.
_PDFIUM_LOCK = threading.Lock()

try:  # Pillow's own decompression-bomb guard (it raises above twice this value).
    from PIL import Image as _PILImage

    _PILImage.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
except Exception:  # noqa: BLE001 - Pillow missing: OCR is unavailable, text layers still work
    _PILImage = None  # type: ignore[assignment]


@dataclass
class ExtractedDocument(Document):
    """A :class:`Document` with extraction details for T06/T09/T10 (fields have defaults, so it can
    be used wherever a ``Document`` is expected)."""

    kind: str = ""  # body | pdf | image | text | other
    invisible_chars: bool = False  # zero-width / invisible characters were removed somewhere
    hidden_kinds: list[str] = field(default_factory=list)  # invisible, white, tiny, offpage...
    notes: list[str] = field(default_factory=list)  # never personal data
    ocr_confidence: float | None = None  # mean word confidence of the OCR'd pages (0-100)

    def note(self, message: str) -> None:
        if message not in self.notes and len(self.notes) < 40:
            self.notes.append(message)


class _Deadline:
    def __init__(self, seconds: float, outer: float | None = None) -> None:
        end = time.monotonic() + seconds
        self.end = min(end, outer) if outer is not None else end

    def left(self) -> float:
        return self.end - time.monotonic()

    def expired(self) -> bool:
        return self.left() <= 0


# --- Public entry points ----------------------------------------------------------------------

def extract_documents(email: Email, deadline: float | None = None) -> list[Document]:
    """The ``"body"`` document, then one document per attachment. Never raises.

    ``deadline`` is an optional ``time.monotonic()`` value after which slow work (OCR, further
    pages) is skipped for every document of this email."""
    docs: list[Document] = []
    try:
        docs.append(body_document(email))
    except Exception as exc:  # noqa: BLE001
        docs.append(ExtractedDocument(source="body", kind="body", error=f"body unreadable: {type(exc).__name__}"))
    for att in list(getattr(email, "attachments", None) or []):
        docs.append(extract_attachment(att, deadline=deadline))
    return docs


def body_document(email: Email) -> ExtractedDocument:
    """Plain body plus visible HTML text (the HTML part is skipped when it only repeats the plain
    body, as in ``multipart/alternative``); hidden HTML text goes to ``hidden_text``."""
    plain = strip_invisible(email.text_body or "")
    visible_html = strip_invisible(email.html_visible_text or "")
    parts = [p for p in (plain,) if p.strip()]
    if visible_html.strip() and not _same_text(plain, visible_html):
        parts.append(visible_html)
    doc = ExtractedDocument(source="body", kind="body")
    doc.visible_text = _cap("\n\n".join(parts))
    doc.hidden_text = _cap(strip_invisible(email.html_hidden_text or ""))
    doc.invisible_chars = bool(getattr(email, "invisible_chars", False)) or any(
        has_invisible(x) for x in (email.text_body or "", email.html_visible_text or "", email.html_hidden_text or ""))
    if doc.hidden_text.strip():
        doc.hidden_kinds.append("html-hidden")
    return doc


def extract_attachment(att: Attachment, deadline: float | None = None) -> ExtractedDocument:
    """One attachment as a document. Never raises."""
    name = _safe_name(getattr(att, "filename", "") or "")
    data = getattr(att, "data", b"") or b""
    if not isinstance(data, (bytes, bytearray)):
        data = b""
    ctype = (getattr(att, "content_type", "") or "").lower()
    kind = _sniff(bytes(data[:4096]), name, ctype)
    try:
        if kind == "pdf":
            return extract_pdf(bytes(data), name, deadline=deadline)
        if kind == "image":
            return extract_image(bytes(data), name, deadline=deadline)
        if kind in ("text", "html", "xml"):
            return _extract_text_file(bytes(data), name, kind)
        doc = ExtractedDocument(source=f"other:{name}", kind="other")
        doc.note(f"{_office_or_other(bytes(data[:4096]), name)} attachment not read")
        return doc
    except Exception as exc:  # noqa: BLE001 - one broken attachment never stops the email
        log.warning("attachment extraction failed: %s", type(exc).__name__)
        prefix = {"pdf": "pdf", "image": "image"}.get(kind, "file")
        return ExtractedDocument(source=f"{prefix}:{name}", kind=kind,
                                 error=f"unreadable attachment: {type(exc).__name__}")


# --- Type sniffing ----------------------------------------------------------------------------

_IMAGE_MAGIC = (
    (b"\x89PNG\r\n\x1a\n", "png"), (b"\xff\xd8\xff", "jpeg"), (b"II*\x00", "tiff"), (b"MM\x00*", "tiff"),
    (b"GIF87a", "gif"), (b"GIF89a", "gif"), (b"BM", "bmp"),
)
_TEXT_EXT = {".txt", ".csv", ".tsv", ".md", ".json", ".text", ".log", ".ini", ".yaml", ".yml"}
_HTML_EXT = {".html", ".htm", ".xhtml"}
_XML_EXT = {".xml"}
_OFFICE_EXT = {".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".odt", ".ods", ".odp", ".rtf", ".pages",
               ".numbers", ".key", ".xlsm", ".docm"}


def _ext(name: str) -> str:
    i = name.rfind(".")
    return name[i:].lower() if i >= 0 else ""


def _sniff(head: bytes, name: str, ctype: str) -> str:
    if b"%PDF-" in head[:1024]:
        return "pdf"
    for magic, _ in _IMAGE_MAGIC:
        if head.startswith(magic):
            return "image"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image"
    if head.startswith(b"PK\x03\x04") or head.startswith(b"\xd0\xcf\x11\xe0"):
        return "other"  # zip / OLE container: office files, archives
    ext = _ext(name)
    if ext == ".pdf" or ctype == "application/pdf":
        return "pdf"  # a PDF without a header in the first KB: pdfplumber decides (likely broken)
    if ext in _HTML_EXT or ctype in ("text/html", "application/xhtml+xml"):
        return "html"
    if ext in _XML_EXT or ctype in ("text/xml", "application/xml"):
        return "xml"
    if ext in _TEXT_EXT or ctype.startswith("text/") or ctype in ("application/json", "application/csv"):
        return "text"
    if ctype.startswith("image/"):
        return "image"  # unknown magic: PIL decides (likely an error)
    return "other"


def _office_or_other(head: bytes, name: str) -> str:
    if _ext(name) in _OFFICE_EXT or head.startswith(b"PK\x03\x04") or head.startswith(b"\xd0\xcf\x11\xe0"):
        return "office or archive"
    return "unsupported"


# --- Text helpers -----------------------------------------------------------------------------

_CTRL_RE = re.compile(r"[\x00-\x08\x0e-\x1f\x7f]")
_BLANKS_RE = re.compile(r"\n{3,}")


def _clean(text: str) -> tuple[str, bool]:
    """(text without invisible and control characters, whether invisible ones were present)."""
    if not text:
        return "", False
    flag = has_invisible(text)
    text = strip_invisible(text)
    text = _CTRL_RE.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))
    return text, flag


def _cap(text: str, limit: int = MAX_TEXT_CHARS) -> str:
    return text if len(text) <= limit else text[:limit]


def _tidy_layout(text: str) -> str:
    """Layout text without trailing spaces, common indentation or runs of blank lines."""
    lines = [ln.rstrip() for ln in text.split("\n")]
    while lines and not lines[0]:
        lines.pop(0)
    while lines and not lines[-1]:
        lines.pop()
    indents = [len(ln) - len(ln.lstrip(" ")) for ln in lines if ln.strip()]
    cut = min(indents) if indents else 0
    if cut:
        lines = [ln[cut:] if len(ln) >= cut else ln.lstrip(" ") for ln in lines]
    return _BLANKS_RE.sub("\n\n", "\n".join(lines))


def _norm_ws(s: str) -> str:
    return " ".join(s.split()).casefold()


def _same_text(a: str, b: str) -> bool:
    na, nb = _norm_ws(a), _norm_ws(b)
    if not na or not nb:
        return False
    return na == nb or nb in na


def _safe_name(name: str) -> str:
    name = strip_invisible(str(name))
    name = _CTRL_RE.sub("", name).replace("\n", " ").replace("\r", " ")
    return name[:200] or "attachment"


def _decode_text(data: bytes) -> str:
    if data.startswith(codecs.BOM_UTF8):
        return data[3:].decode("utf-8", "replace")
    if data.startswith(codecs.BOM_UTF16_LE) or data.startswith(codecs.BOM_UTF16_BE):
        return data.decode("utf-16", "replace")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("cp1252", "replace")


# --- Text-like attachments --------------------------------------------------------------------

_XML_LEAF_RE = re.compile(r"<([A-Za-z_][\w:.\-]{0,80})(?:\s[^<>]{0,1000})?>([^<>]{1,2000})</\1\s*>")
_TAG_RE = re.compile(r"<[^<>]{0,2000}>")


def _xml_text(xml: str) -> str:
    """``<ram:GrandTotalAmount>1234.50</ram:GrandTotalAmount>`` -> ``GrandTotalAmount: 1234.50``."""
    out: list[str] = []
    for m in _XML_LEAF_RE.finditer(xml):
        value = " ".join(html_lib.unescape(m.group(2)).split())
        if value:
            out.append(f"{m.group(1).rsplit(':', 1)[-1]}: {value}")
        if len(out) > 20_000:
            break
    if out:
        return "\n".join(out)
    return " ".join(html_lib.unescape(_TAG_RE.sub(" ", xml)).split())


def _extract_text_file(data: bytes, name: str, kind: str) -> ExtractedDocument:
    doc = ExtractedDocument(source=f"file:{name}", kind="text", pages=1)
    text = _decode_text(data[: 4 * MAX_TEXT_CHARS])
    if kind == "html":
        try:
            from .ingest import split_html_ex

            visible, hidden, _flag = split_html_ex(text)
        except Exception as exc:  # noqa: BLE001
            doc.note(f"html attachment not analysed: {type(exc).__name__}")
            visible, hidden = "", " ".join(html_lib.unescape(_TAG_RE.sub(" ", text)).split())
        visible, f1 = _clean(visible)
        hidden, f2 = _clean(hidden)
        doc.visible_text, doc.hidden_text = _cap(visible), _cap(hidden)
        doc.invisible_chars = f1 or f2
        if doc.hidden_text.strip():
            doc.hidden_kinds.append("html-hidden")
        return doc
    if kind == "xml":
        text = _xml_text(text[: 4 * MAX_TEXT_CHARS])
    text, flag = _clean(text)
    doc.visible_text = _cap(text)
    doc.invisible_chars = flag
    return doc


# --- PDF ----------------------------------------------------------------------------------------
#
# pdfminer knows each glyph's text render mode (``Tr``) but does not keep it on the glyph. A layout
# device subclass records it as ``render_mode`` on every character, and pdfplumber copies it into
# the character dicts once the attribute name is in its allow-list.

_RENDER_MODE_OK = False
_Device: Any = None
_Interpreter: Any = None
try:
    import pdfplumber
    import pdfplumber.page as _plumber_page
    from pdfminer.pdfinterp import PDFPageInterpreter
    from pdfminer.pdfpage import PDFPage
    from pdfminer.pdftypes import resolve1
    from pdfminer.psparser import literal_name
    from pdfminer.utils import apply_matrix_pt

    def _num(v: Any, default: float) -> float:
        try:
            f = float(resolve1(v))
        except (TypeError, ValueError):
            return default
        return default if math.isnan(f) else f

    class _StateInterpreter(PDFPageInterpreter):  # type: ignore[misc]
        """Also follows what pdfminer ignores: the fill / stroke alpha of ExtGState (``gs``) and
        the clipping path (``W n``, as a bounding box), both saved and restored with ``q`` / ``Q``
        and inherited by Form XObjects. The device reads the current values from ``device._xstate``
        (pdfminer hands the device copies of the graphic state)."""

        _inherit: dict[str, Any] | None = None

        def init_resources(self, resources):  # type: ignore[no-untyped-def]
            super().init_resources(resources)
            ext = resolve1(resources.get("ExtGState")) if isinstance(resources, dict) else None
            self._extg = ext if isinstance(ext, dict) else {}

        def init_state(self, ctm):  # type: ignore[no-untyped-def]
            super().init_state(ctm)
            self._x = dict(self._inherit) if self._inherit else {"ca": 1.0, "CA": 1.0, "clip": None}
            self._xstack: list[dict[str, Any]] = []
            self._sync()

        def _sync(self) -> None:
            self.device._xstate = self._x

        def do_Do(self, xobjid_arg):  # type: ignore[no-untyped-def]
            try:
                super().do_Do(xobjid_arg)
            finally:
                self._sync()  # a form's own state ends with it

        def subinterp(self):  # type: ignore[no-untyped-def]
            interp = super().subinterp()
            interp._inherit = dict(self._x)
            return interp

        def do_q(self):  # type: ignore[no-untyped-def]
            super().do_q()
            if len(self._xstack) < 1000:
                self._xstack.append(dict(self._x))

        def do_Q(self):  # type: ignore[no-untyped-def]
            super().do_Q()
            if self._xstack:
                self._x = self._xstack.pop()
            self._sync()

        def do_gs(self, name):  # type: ignore[no-untyped-def]
            try:
                params = resolve1(getattr(self, "_extg", {}).get(literal_name(name)))
            except Exception:  # noqa: BLE001
                params = None
            if isinstance(params, dict):
                if "ca" in params:
                    self._x["ca"] = max(0.0, min(1.0, _num(params.get("ca"), 1.0)))
                if "CA" in params:
                    self._x["CA"] = max(0.0, min(1.0, _num(params.get("CA"), 1.0)))
            self._sync()

        def _clip(self) -> None:
            pts: list[tuple[float, float]] = []
            for seg in self.curpath[:2000]:
                nums = [v for v in seg[1:] if isinstance(v, (int, float))]
                pts.extend(zip(nums[0::2], nums[1::2]))
            if not pts:
                return
            dev = [apply_matrix_pt(self.ctm, p) for p in pts]
            box = (min(p[0] for p in dev), min(p[1] for p in dev), max(p[0] for p in dev), max(p[1] for p in dev))
            old = self._x.get("clip")
            if old is not None:
                box = (max(box[0], old[0]), max(box[1], old[1]), min(box[2], old[2]), min(box[3], old[3]))
            self._x["clip"] = box
            self._sync()

        def do_W(self):  # type: ignore[no-untyped-def]
            self._clip()

        def do_W_a(self):  # type: ignore[no-untyped-def]
            self._clip()

    class _RenderModeDevice(_plumber_page.PDFPageAggregatorWithMarkedContent):  # type: ignore[misc]
        """Records on each object what pdfplumber does not keep: the text render mode, the drawing
        order (``seq``), the fill alpha, and whether a glyph lies outside the clipping box."""

        _tr = 0
        _seq = 0

        def _next_seq(self) -> int:
            self._seq += 1
            return self._seq

        def render_string(self, textstate, seq, ncs, graphicstate):  # type: ignore[no-untyped-def]
            try:
                self._tr = int(getattr(textstate, "render", 0) or 0)
            except (TypeError, ValueError):
                self._tr = 0
            return super().render_string(textstate, seq, ncs, graphicstate)

        def render_char(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            adv = super().render_char(*args, **kwargs)
            objs = getattr(self.cur_item, "_objs", None)
            if objs:
                obj = objs[-1]
                obj.render_mode = self._tr
                obj.seq = self._next_seq()
                x = getattr(self, "_xstate", None) or {}
                obj.fill_alpha = float(x.get("CA" if self._tr in (1, 5) else "ca", 1.0))
                clip = x.get("clip")
                if clip is not None:
                    cx, cy = (obj.x0 + obj.x1) / 2, (obj.y0 + obj.y1) / 2
                    obj.clipped = not (clip[0] - 0.5 <= cx <= clip[2] + 0.5 and clip[1] - 0.5 <= cy <= clip[3] + 0.5)
            return adv

        def paint_path(self, gstate, stroke, fill, evenodd, path):  # type: ignore[no-untyped-def]
            objs = self.cur_item._objs
            n = len(objs)
            super().paint_path(gstate, stroke, fill, evenodd, path)
            x = getattr(self, "_xstate", None) or {}
            for obj in objs[n:]:
                obj.seq = self._next_seq()
                obj.fill_alpha = float(x.get("ca", 1.0))

        def render_image(self, name, stream):  # type: ignore[no-untyped-def]
            super().render_image(name, stream)
            objs = getattr(self.cur_item, "_objs", None)
            if objs:
                objs[-1].seq = self._next_seq()

    _plumber_page.ALL_ATTRS.update({"render_mode", "seq", "fill_alpha", "clipped"})
    _Device = _RenderModeDevice
    _Interpreter = _StateInterpreter
    _RENDER_MODE_OK = True
except Exception:  # noqa: BLE001 - pdfplumber missing or changed: colour/size checks still run
    pdfplumber = None  # type: ignore[assignment]


def _layout_with_render_mode(page: Any) -> None:
    """Build the page layout with the recording device (pdfplumber reuses ``page._layout``)."""
    if not _RENDER_MODE_OK or hasattr(page, "_layout"):
        return
    device = _Device(page.pdf.rsrcmgr, pageno=page.page_number, laparams=page.pdf.laparams)
    interpreter = _Interpreter(page.pdf.rsrcmgr, device)
    interpreter.process_page(page.page_obj)
    page._layout = device.get_result()


_DO_RE = re.compile(rb"/([^\s/\[\]()<>{}%]{1,127})\s*Do(?![A-Za-z0-9])")
_FLATE = ("FlateDecode", "Fl")
_PRE_FILTERS = ("ASCIIHexDecode", "AHx", "ASCII85Decode", "A85")
_MAX_FORM_DEPTH = 12


def _filter_names(stream: Any) -> list[str]:
    filters = stream.get_filters() if hasattr(stream, "get_filters") else []
    out = []
    for f in filters or []:
        f = f[0] if isinstance(f, tuple) else f
        out.append(str(getattr(resolve1(f), "name", f)))
    return out


def _stream_scan(stream: Any, limit: int) -> tuple[int, dict[bytes, int]] | None:
    """Decoded size of a content stream and how often it draws each named XObject (``/Fm1 Do``),
    or ``None`` when it would inflate beyond ``limit`` bytes. Inflation is bounded: at most
    ``limit`` bytes are ever produced."""
    try:
        stream = resolve1(stream)
        raw = getattr(stream, "rawdata", None)
        if raw is None:
            data = getattr(stream, "data", None) or b""  # already decoded by pdfminer
        else:
            data = raw
            for name in _filter_names(stream):
                if name in _FLATE:
                    d = zlib.decompressobj()
                    out = d.decompress(data, limit + 1)
                    if len(out) > limit or d.unconsumed_tail:
                        return None
                    data = out
                elif name in ("ASCIIHexDecode", "AHx"):
                    from pdfminer.ascii85 import asciihexdecode

                    data = asciihexdecode(data)
                elif name in ("ASCII85Decode", "A85"):
                    from pdfminer.ascii85 import ascii85decode

                    data = ascii85decode(data)
                else:
                    break  # LZW, RunLength...: bounded ratios, counted at this size
        if len(data) > limit:
            return None
        counts: dict[bytes, int] = {}
        if b"Do" in data:
            for m in _DO_RE.finditer(data):
                counts[m.group(1)] = counts.get(m.group(1), 0) + 1
        return len(data), counts
    except zlib.error:
        return 0, {}  # corrupt stream: pdfminer will report it
    except Exception:  # noqa: BLE001
        return 0, {}


class _StreamBudget:
    """Decoded content bytes a page makes pdfminer interpret: its content streams plus every Form
    XObject it draws, recursively, counted once per ``Do`` (a 1 KB form drawn 10,000 times is
    10 MB of work). A page above ``MAX_PAGE_STREAM_BYTES`` or a document above
    ``MAX_DOC_STREAM_BYTES`` is not interpreted at all."""

    def __init__(self) -> None:
        self.total = 0
        self._forms: dict[Any, int | None] = {}

    def page_cost(self, page_obj: Any) -> int | None:
        limit = MAX_PAGE_STREAM_BYTES
        try:
            contents = getattr(page_obj, "contents", None) or []
            if len(contents) > 200:
                return None
            cost = 0
            draws: dict[bytes, int] = {}
            for st in contents:
                scan = _stream_scan(st, limit - cost)
                if scan is None:
                    return None
                cost += scan[0]
                for k, n in scan[1].items():
                    draws[k] = draws.get(k, 0) + n
            resources = resolve1(getattr(page_obj, "resources", None) or {})
            extra = self._draws_cost(draws, resources, 0, frozenset(), limit - cost)
            return None if extra is None else cost + extra
        except Exception:  # noqa: BLE001
            return 0

    def _draws_cost(self, draws: dict[bytes, int], resources: Any, depth: int, stack: frozenset,
                    limit: int) -> int | None:
        if not draws:
            return 0
        xobjects = resolve1(resources.get("XObject")) if isinstance(resources, dict) else None
        if not isinstance(xobjects, dict):
            return 0
        total = 0
        for name, n in draws.items():
            ref = xobjects.get(name.decode("latin-1"))
            if ref is None:
                continue
            xobj = resolve1(ref)
            attrs = getattr(xobj, "attrs", None)
            if not isinstance(attrs, dict) or str(getattr(resolve1(attrs.get("Subtype")), "name", "")) != "Form":
                continue
            key = getattr(ref, "objid", None) or id(xobj)
            cost = self._form_cost(key, xobj, resources, depth, stack, limit)
            if cost is None:
                return None
            total += n * cost
            if total > limit:
                return None
        return total

    def _form_cost(self, key: Any, xobj: Any, resources: Any, depth: int, stack: frozenset,
                   limit: int) -> int | None:
        if key in stack or depth >= _MAX_FORM_DEPTH:
            return None  # a form that draws itself, or nesting deeper than any real document
        if key in self._forms:
            return self._forms[key]
        scan = _stream_scan(xobj, limit)
        if scan is None:
            self._forms[key] = None
            return None
        own = resolve1(xobj.attrs.get("Resources"))
        inner = self._draws_cost(scan[1], own if isinstance(own, dict) else resources, depth + 1,
                                 stack | {key}, limit - scan[0])
        cost = None if inner is None else scan[0] + inner
        self._forms[key] = cost
        return cost


def _to_rgb(color: Any) -> tuple[float, float, float] | None:
    """A pdfminer colour tuple as RGB in 0..1 (gray, RGB or CMYK by component count)."""
    if color is None:
        return None
    if not isinstance(color, (tuple, list)):
        color = (color,)
    try:
        comps = [float(c) for c in color]
    except (TypeError, ValueError):
        return None  # pattern colour or unknown
    if any(math.isnan(c) for c in comps):
        return None
    comps = [min(1.0, max(0.0, c)) for c in comps]
    if len(comps) == 1:
        return (comps[0],) * 3  # type: ignore[return-value]
    if len(comps) == 3:
        return comps[0], comps[1], comps[2]
    if len(comps) == 4:
        c, m, y, k = comps
        return (1 - c) * (1 - k), (1 - m) * (1 - k), (1 - y) * (1 - k)
    return None


def _lum(rgb: tuple[float, float, float]) -> float:
    def lin(c: float) -> float:
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = rgb
    return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b)


def _contrast(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    la, lb = _lum(a), _lum(b)
    hi, lo = max(la, lb), min(la, lb)
    return (hi + 0.05) / (lo + 0.05)


_WHITE = (1.0, 1.0, 1.0)
LOW_CONTRAST = 1.4  # same threshold as hidden HTML text (T03)


class _Backgrounds:
    """Filled rectangles and images of a page, to know what lies behind (and over) a glyph."""

    def __init__(self, page: Any) -> None:
        self.rects: list[tuple[float, float, float, float, float, tuple[float, float, float] | None]] = []
        self.images: list[tuple[float, float, float, float]] = []
        # Opaque shapes drawn after some text (filled rectangles and images): (seq, x0, x1, top, bottom).
        self.covers: list[tuple[int, float, float, float, float]] = []
        self.scan_images: list[tuple[float, float, float, float]] = []
        try:
            px0, ptop, px1, pbottom = (float(v) for v in page.bbox)
            page_area = max(1.0, (px1 - px0) * (pbottom - ptop))
        except Exception:  # noqa: BLE001
            page_area = 1e12
        try:
            for r in (page.rects or [])[:MAX_RECTS_FOR_BACKGROUND]:
                if not r.get("fill"):
                    continue
                x0, x1, top, bottom = float(r["x0"]), float(r["x1"]), float(r["top"]), float(r["bottom"])
                area = max(0.0, x1 - x0) * max(0.0, bottom - top)
                self.rects.append((x0, x1, top, bottom, area, _to_rgb(r.get("non_stroking_color"))))
                seq = r.get("seq")
                if isinstance(seq, int) and float(r.get("fill_alpha", 1.0) or 0.0) >= 0.95:
                    self.covers.append((seq, x0, x1, top, bottom))
        except Exception:  # noqa: BLE001
            self.rects = []
        try:
            for im in (page.images or [])[:500]:
                box = (float(im["x0"]), float(im["x1"]), float(im["top"]), float(im["bottom"]))
                self.images.append(box)
                if (box[1] - box[0]) * (box[3] - box[2]) >= 0.5 * page_area:
                    self.scan_images.append(box)  # a scanned page (its OCR layer is visible text)
                seq = im.get("seq")
                if isinstance(seq, int):
                    self.covers.append((seq, box[0], box[1], box[2], box[3]))
        except Exception:  # noqa: BLE001
            self.images = []
        self.covers = self.covers[:MAX_RECTS_FOR_BACKGROUND]

    def over_image(self, x: float, y: float) -> bool:
        return any(x0 <= x <= x1 and t <= y <= b for x0, x1, t, b in self.images)

    def over_scan(self, x: float, y: float) -> bool:
        return any(x0 <= x <= x1 and t <= y <= b for x0, x1, t, b in self.scan_images)

    def covered(self, seq: Any, x0: float, x1: float, top: float, bottom: float) -> bool:
        """An opaque rectangle or image drawn after the glyph covers all of it."""
        if not isinstance(seq, int) or not self.covers:
            return False
        tol = 0.5
        for s, cx0, cx1, ct, cb in self.covers:
            if s > seq and cx0 - tol <= x0 and x1 <= cx1 + tol and ct - tol <= top and bottom <= cb + tol:
                return True
        return False

    def colour_at(self, x: float, y: float) -> tuple[float, float, float] | None:
        """Fill colour of the smallest filled rectangle under the point; white (the page) if none;
        ``None`` when the point is over an image (unknown background)."""
        best: tuple[float, tuple[float, float, float] | None] | None = None
        for x0, x1, t, b, area, rgb in self.rects:
            if x0 <= x <= x1 and t <= y <= b and (best is None or area < best[0]):
                best = (area, rgb)
        if best is not None:
            return best[1]
        if self.over_image(x, y):
            return None
        return _WHITE


# A glyph over an image whose rendered box is this uniform (grey levels 0-255) cannot be seen.
_UNIFORM_RANGE = 24
_MAX_RENDER_CHECKS = 5_000


def _hidden_kind(ch: dict[str, Any], page_box: tuple[float, float, float, float], bg: _Backgrounds) -> str | None:
    """Why a glyph is not visible, or ``None`` when it is (or might be) visible. ``"?image"`` means
    the glyph lies over an image: only a render can tell (see :func:`_check_over_images`)."""
    text = ch.get("text") or ""
    if not text:
        return None
    try:
        x0, x1, top, bottom = float(ch["x0"]), float(ch["x1"]), float(ch["top"]), float(ch["bottom"])
    except (KeyError, TypeError, ValueError):
        return None
    cx, cy = (x0 + x1) / 2, (top + bottom) / 2
    mode = ch.get("render_mode", 0)
    if mode in (3, 7):
        # Invisible glyphs over a full-page picture are the OCR layer of a searchable scan: they
        # describe what the picture shows, so they are read as visible text.
        if bg.over_scan(cx, cy):
            return None
        return "invisible"
    if ch.get("clipped"):
        return "clipped"
    try:
        alpha = float(ch.get("fill_alpha", 1.0))
    except (TypeError, ValueError):
        alpha = 1.0
    if alpha < 0.1:
        return "transparent"
    px0, ptop, px1, pbottom = page_box
    if x1 <= px0 or x0 >= px1 or bottom <= ptop or top >= pbottom:
        return "offpage"
    size = ch.get("size")
    try:
        size_f = float(size) if size is not None else 10.0
    except (TypeError, ValueError):
        size_f = 10.0
    if size_f < MIN_FONT_SIZE:
        return "tiny"
    if text.strip() and (x1 - x0) < 0.08 * size_f and len(text.strip()) == 1:
        return "squeezed"  # horizontal scaling near zero
    if bg.covered(ch.get("seq"), x0, x1, top, bottom):
        return "covered"
    if mode in (1, 5):
        colour = _to_rgb(ch.get("stroking_color"))
    else:
        colour = _to_rgb(ch.get("non_stroking_color"))
    if colour is None:
        return None
    back = bg.colour_at(cx, cy)
    if back is None:
        return "?image"
    if _contrast(colour, back) < LOW_CONTRAST:
        return "white" if min(colour) >= 0.85 else "low-contrast"
    return None


def _check_over_images(page: Any, index: int, chars: list[dict[str, Any]],
                       renderer: "_PageRenderer | None") -> set[int]:
    """Best effort for glyphs drawn over an image: render the page and call a glyph hidden when its
    box is uniform in the render (white text on a white picture shows nothing). Returns the ids of
    the hidden glyphs."""
    hidden: set[int] = set()
    if renderer is None or not chars:
        return hidden
    scale = 2.0
    try:
        img = renderer.render(index, scale)
    except Exception:  # noqa: BLE001
        return hidden
    try:
        px0, ptop = float(page.bbox[0]), float(page.bbox[1])
        w, h = img.size
        for ch in chars[:_MAX_RENDER_CHECKS]:
            if not (ch.get("text") or "").strip():
                continue
            x0 = int((float(ch["x0"]) - px0) * scale)
            x1 = int(math.ceil((float(ch["x1"]) - px0) * scale))
            t = int((float(ch["top"]) - ptop) * scale)
            b = int(math.ceil((float(ch["bottom"]) - ptop) * scale))
            x0, x1, t, b = max(0, x0), min(w, x1), max(0, t), min(h, b)
            if x1 - x0 < 1 or b - t < 1:
                continue
            lo, hi = img.crop((x0, t, x1, b)).getextrema()
            if hi - lo <= _UNIFORM_RANGE:
                hidden.add(id(ch))
    except Exception:  # noqa: BLE001
        return hidden
    finally:
        try:
            img.close()
        except Exception:  # noqa: BLE001
            pass
    return hidden


def _tables_text(page: Any) -> str:
    try:
        tables = page.extract_tables() or []
    except Exception:  # noqa: BLE001
        return ""
    out: list[str] = []
    for table in tables[:20]:
        rows = [r for r in (table or []) if r and any((c or "").strip() for c in r)]
        if len(rows) < 2 or max(len(r) for r in rows) < 2:
            continue
        out.append("[table]")
        for r in rows[:500]:
            out.append(" | ".join(" ".join((c or "").split()) for c in r))
    return "\n".join(out)


def _meta_value(v: Any) -> str:
    try:
        if isinstance(v, bytes):
            v = v.decode("utf-8", "replace")
        if isinstance(v, (list, tuple)):
            v = " ".join(_meta_value(x) for x in v[:50])
        s = str(v)
    except Exception:  # noqa: BLE001
        return ""
    s, _ = _clean(s)
    return " ".join(s.split())[:MAX_META_VALUE]


_STD_META = ("Title", "Subject", "Keywords", "Author", "Creator", "Producer")


def _pdf_metadata(pdf: Any, doc: ExtractedDocument) -> None:
    meta: dict[str, str] = {}
    try:
        items = list((pdf.metadata or {}).items())
    except Exception:  # noqa: BLE001
        items = []
    for k, v in items[: MAX_META_KEYS * 2]:
        key = _meta_value(k).lstrip("/")[:80]
        if not key or len(meta) >= MAX_META_KEYS:
            continue
        value = _meta_value(v)
        if value:
            meta[key] = value
    # XMP packet (catalog /Metadata), as text.
    try:
        catalog = pdf.doc.catalog
        xmp_ref = catalog.get("Metadata") if isinstance(catalog, dict) else None
        if xmp_ref is not None:
            stream = resolve1(xmp_ref)
            if _stream_scan(stream, MAX_XMP_BYTES) is not None:
                data = stream.get_data()[:MAX_XMP_BYTES]
                text = " ".join(html_lib.unescape(_TAG_RE.sub(" ", data.decode("utf-8", "replace"))).split())
                text, _ = _clean(text)
                if text:
                    meta["XMP"] = text[:MAX_META_VALUE * 4]
            else:
                doc.note("XMP metadata too large, not read")
    except Exception:  # noqa: BLE001
        pass
    for k in _STD_META:  # standard keys always present (empty when missing)
        meta.setdefault(k, "")
    doc.metadata = meta


def _acroform_values(pdf: Any) -> list[str]:
    out: list[str] = []
    try:
        form = resolve1(pdf.doc.catalog.get("AcroForm"))
        if not isinstance(form, dict):
            return out
        stack = list(resolve1(form.get("Fields")) or [])[:MAX_FORM_FIELDS]
        seen = 0
        while stack and seen < MAX_FORM_FIELDS:
            seen += 1
            field_obj = resolve1(stack.pop())
            if not isinstance(field_obj, dict):
                continue
            kids = resolve1(field_obj.get("Kids"))
            if isinstance(kids, list):
                stack.extend(kids[:MAX_FORM_FIELDS])
            value = field_obj.get("V")
            if value is None:
                continue
            value = _meta_value(resolve1(value))
            if value:
                name = _meta_value(resolve1(field_obj.get("T") or "")) or "field"
                out.append(f"{name}: {value}")
    except Exception:  # noqa: BLE001
        pass
    return out


def _catalog_notes(pdf: Any, doc: ExtractedDocument) -> None:
    try:
        catalog = pdf.doc.catalog
        names = resolve1(catalog.get("Names")) if isinstance(catalog, dict) else None
        if isinstance(names, dict):
            if names.get("EmbeddedFiles") is not None:
                doc.note("pdf has embedded files (not read)")
            if names.get("JavaScript") is not None:
                doc.note("pdf contains javascript")
        if isinstance(catalog, dict) and catalog.get("OpenAction") is not None:
            action = resolve1(catalog.get("OpenAction"))
            if isinstance(action, dict) and "JavaScript" in str(resolve1(action.get("S"))):
                doc.note("pdf contains javascript")
    except Exception:  # noqa: BLE001
        pass


def _page_count(pdf: Any) -> int | None:
    try:
        pages = resolve1(pdf.doc.catalog.get("Pages"))
        count = resolve1(pages.get("Count")) if isinstance(pages, dict) else None
        return int(count) if isinstance(count, int) and 0 <= count < 10**7 else None
    except Exception:  # noqa: BLE001
        return None


def _is_password_error(exc: BaseException) -> bool:
    seen = 0
    while exc is not None and seen < 5:
        name = type(exc).__name__
        if "Password" in name or "Encrypt" in name:
            return True
        if "password" in str(exc).lower()[:200]:
            return True
        exc = exc.__cause__ or exc.__context__ or (exc.args[0] if exc.args and isinstance(exc.args[0], BaseException) else None)  # type: ignore[assignment]
        seen += 1
    return False


def extract_pdf(data: bytes, name: str = "document.pdf", deadline: float | None = None) -> ExtractedDocument:
    """Text layer, hidden text, metadata and OCR fallback of one PDF, read in a memory-limited
    child process with a time limit (ARCHITECTURE 7c). Never raises."""
    return _run_isolated("pdf", data, name, deadline)


def _extract_pdf_local(data: bytes, name: str = "document.pdf", deadline: float | None = None) -> ExtractedDocument:
    """:func:`extract_pdf` in the current process (the child process runs this)."""
    doc = ExtractedDocument(source=f"pdf:{name}", kind="pdf")
    budget = _Deadline(DOC_TIME_BUDGET, deadline)
    if pdfplumber is None:
        doc.error = "pdf support unavailable"
        return doc
    try:
        pdf = pdfplumber.open(io.BytesIO(data))
    except Exception as exc:  # noqa: BLE001
        if _is_password_error(exc):
            doc.error = "encrypted PDF (password protected)"
            return doc
        _pypdf_fallback(data, doc, f"broken PDF: {type(_root(exc)).__name__}")
        return doc
    try:
        _read_pdf(pdf, doc, budget, _PageRenderer(data))
    except Exception as exc:  # noqa: BLE001
        if _is_password_error(exc):
            doc.error = "encrypted PDF (password protected)"
        else:
            if not doc.visible_text.strip():
                _pypdf_fallback(data, doc, f"broken PDF: {type(_root(exc)).__name__}")
            else:
                doc.error = f"PDF partly unreadable: {type(_root(exc)).__name__}"
    finally:
        try:
            pdf.close()
        except Exception:  # noqa: BLE001
            pass
    return doc


def _root(exc: BaseException) -> BaseException:
    inner = exc.args[0] if exc.args and isinstance(exc.args[0], BaseException) else None
    return inner or exc.__cause__ or exc


class _PageRenderer:
    """Renders PDF pages with pdfium (opened once per document, only when a page needs OCR)."""

    def __init__(self, data: bytes) -> None:
        self.data = data
        self._doc: Any = None
        self._failed = False

    def render(self, index: int, scale: float) -> Any:
        import pypdfium2

        with _PDFIUM_LOCK:
            if self._doc is None and not self._failed:
                try:
                    self._doc = pypdfium2.PdfDocument(self.data)
                except Exception:
                    self._failed = True
                    raise
            if self._doc is None:
                raise RuntimeError("pdf could not be opened for rendering")
            page = self._doc[index]
            try:
                bitmap = page.render(scale=scale, grayscale=True)
                try:
                    return bitmap.to_pil().copy()
                finally:
                    bitmap.close()
            finally:
                page.close()

    def close(self) -> None:
        with _PDFIUM_LOCK:
            if self._doc is not None:
                try:
                    self._doc.close()
                except Exception:  # noqa: BLE001
                    pass
                self._doc = None


def _read_pdf(pdf: Any, doc: ExtractedDocument, budget: _Deadline, renderer: "_PageRenderer | None" = None) -> None:
    try:
        _read_pdf_pages(pdf, doc, budget, renderer)
    finally:
        if renderer is not None:
            renderer.close()


def _read_pdf_pages(pdf: Any, doc: ExtractedDocument, budget: _Deadline, renderer: "_PageRenderer | None") -> None:
    try:
        if getattr(pdf.doc, "encryption", None):
            doc.note("pdf encrypted without a user password")
    except Exception:  # noqa: BLE001
        pass
    _pdf_metadata(pdf, doc)
    _catalog_notes(pdf, doc)
    total = _page_count(pdf)
    visible_parts: list[str] = []
    hidden_parts: list[str] = []
    ocr_pages = 0
    ocr_confs: list[float] = []
    annotations: list[str] = []
    read = 0
    doctop = 0.0
    skipped_for_time = False
    streams = _StreamBudget()
    for i, page_obj in enumerate(PDFPage.create_pages(pdf.doc)):
        if i >= MAX_PDF_PAGES:
            doc.note(f"only the first {MAX_PDF_PAGES} pages were read")
            break
        if budget.expired():
            skipped_for_time = True
            break
        page = _plumber_page.Page(pdf, page_obj, page_number=i + 1, initial_doctop=doctop)
        try:
            doctop += float(page.height)
        except Exception:  # noqa: BLE001
            pass
        read += 1
        cost = streams.page_cost(page_obj)
        if cost is None:
            doc.note(f"page {i + 1}: content too large, not read")
            doc.error = doc.error or "PDF page content too large (possible decompression bomb)"
            continue
        if streams.total + cost > MAX_DOC_STREAM_BYTES:
            doc.note(f"page {i + 1}: document content too large, the rest was not read")
            doc.error = doc.error or "PDF content too large (possible decompression bomb)"
            break
        streams.total += cost
        try:
            vis, hid, kinds, needs_ocr = _read_page(page, doc, renderer, i)
        except Exception as exc:  # noqa: BLE001
            if _is_password_error(exc):
                raise
            doc.note(f"page {i + 1}: unreadable ({type(_root(exc)).__name__})")
            doc.error = doc.error or f"PDF page unreadable: {type(_root(exc)).__name__}"
            vis, hid, kinds, needs_ocr = "", "", [], False
        for k in kinds:
            if k not in doc.hidden_kinds:
                doc.hidden_kinds.append(k)
        try:
            for a in (page.annots or [])[:MAX_ANNOTATIONS]:
                for key in ("contents", "title"):
                    val = _meta_value(a.get(key) or "")
                    if val:
                        annotations.append(val)
        except Exception:  # noqa: BLE001
            pass
        if needs_ocr:
            if ocr_pages >= MAX_OCR_PAGES:
                doc.note(f"only {MAX_OCR_PAGES} pages were OCR'd")
            elif budget.expired():
                skipped_for_time = True
            else:
                text, conf, problem = _ocr_pdf_page(page, i, budget, renderer)
                if problem:
                    doc.note(f"page {i + 1}: {problem}")
                if text is None and not doc.error:
                    doc.error = f"page {i + 1} could not be read ({problem or 'OCR failed'})"
                if text is not None:
                    ocr_pages += 1
                    doc.ocr_used = True
                    if conf is not None:
                        ocr_confs.append(conf)
                    vis = (vis + "\n" + text).strip() if vis.strip() else text
        if vis.strip():
            visible_parts.append(vis)
        if hid.strip():
            hidden_parts.append(hid)
        try:
            page.close()
        except Exception:  # noqa: BLE001
            pass
    doc.pages = total if total is not None else read
    form_values = _acroform_values(pdf)
    if form_values:
        visible_parts.append("[form fields]\n" + "\n".join(form_values))
    if annotations:
        doc.metadata["Annotations"] = " | ".join(annotations)[:MAX_META_VALUE]
    visible, f1 = _clean("\n\n".join(visible_parts))
    hidden, f2 = _clean("\n".join(hidden_parts))
    doc.visible_text = _cap(visible)
    doc.hidden_text = _cap(hidden)
    doc.invisible_chars = doc.invisible_chars or f1 or f2
    if ocr_confs:
        doc.ocr_confidence = round(sum(ocr_confs) / len(ocr_confs), 1)
    if skipped_for_time:
        doc.note("time budget reached, the rest of the document was not read")
        doc.error = doc.error or "document only partly read (time limit)"
    if read == 0 and not doc.error:
        doc.error = "PDF has no pages"


def _read_page(page: Any, doc: ExtractedDocument, renderer: "_PageRenderer | None" = None,
               index: int = 0) -> tuple[str, str, list[str], bool]:
    """(visible text, hidden text, hidden kinds, needs OCR) for one page."""
    _layout_with_render_mode(page)
    chars = page.chars
    if len(chars) > MAX_CHARS_PER_PAGE:
        doc.note("page with too many characters, truncated")
    try:
        x0, top, x1, bottom = (float(v) for v in page.bbox)
    except Exception:  # noqa: BLE001
        x0, top, x1, bottom = 0.0, 0.0, 1e9, 1e9
    bg = _Backgrounds(page)
    hidden_ids: set[int] = set()
    kinds: list[str] = []
    over_images: list[dict[str, Any]] = []
    for ch in chars[:MAX_CHARS_PER_PAGE]:
        kind = _hidden_kind(ch, (x0, top, x1, bottom), bg)
        if kind == "?image":
            over_images.append(ch)
            continue
        if kind:
            hidden_ids.add(id(ch))  # hidden spaces too, so hidden words stay apart
            if kind not in kinds and (ch.get("text") or "").strip():
                kinds.append(kind)
    if over_images:
        unseen = _check_over_images(page, index, over_images, renderer)
        if unseen:
            hidden_ids |= unseen
            if "over-image" not in kinds:
                kinds.append("over-image")
    over = {id(ch) for ch in chars[MAX_CHARS_PER_PAGE:]}

    def keep_visible(obj: dict[str, Any]) -> bool:
        if obj.get("object_type") != "char":
            return True
        return id(obj) not in hidden_ids and id(obj) not in over

    def keep_hidden(obj: dict[str, Any]) -> bool:
        return obj.get("object_type") == "char" and id(obj) in hidden_ids

    visible_text = ""
    tables = ""
    n_visible = sum(1 for ch in chars[:MAX_CHARS_PER_PAGE]
                    if id(ch) not in hidden_ids and (ch.get("text") or "").strip())
    if n_visible:
        vpage = page.filter(keep_visible) if hidden_ids or over else page
        try:
            visible_text = _tidy_layout(vpage.extract_text(layout=True) or "")
        except Exception:  # noqa: BLE001
            visible_text = vpage.extract_text() or ""
        tables = _tables_text(vpage)
    hidden_text = ""
    if any((ch.get("text") or "").strip() for ch in chars[:MAX_CHARS_PER_PAGE] if id(ch) in hidden_ids):
        try:
            # Tolerance relative to the glyph size: 1 pt text has sub-point word gaps.
            hidden_text = page.filter(keep_hidden).extract_text(x_tolerance_ratio=0.15) or ""
        except Exception:  # noqa: BLE001
            hidden_text = "".join(ch.get("text", "") for ch in chars if id(ch) in hidden_ids)
    if tables:
        visible_text = (visible_text + "\n" + tables).strip()
    needs_ocr = False
    if n_visible < MIN_PAGE_TEXT_CHARS:
        try:
            has_graphics = bool(page.images) or len(page.curves) > 5 or len(page.rects) > 5 or bool(page.lines)
        except Exception:  # noqa: BLE001
            has_graphics = True
        needs_ocr = has_graphics or n_visible > 0
    return visible_text, hidden_text, kinds, needs_ocr


def _ocr_pdf_page(page: Any, index: int, budget: _Deadline,
                  renderer: "_PageRenderer | None") -> tuple[str | None, float | None, str | None]:
    """Render one page (pixel-capped) and OCR it: (text, confidence, problem note)."""
    try:
        for im in page.images or []:
            w, h = im.get("srcsize") or (0, 0)
            if float(w) * float(h) > MAX_EMBEDDED_IMAGE_PIXELS:
                return None, None, "embedded image too large, not OCR'd"
    except Exception:  # noqa: BLE001
        pass
    try:
        width_in = max(float(page.width), 1.0) / 72.0
        height_in = max(float(page.height), 1.0) / 72.0
    except Exception:  # noqa: BLE001
        return None, None, "page size unknown, not OCR'd"
    dpi = float(OCR_DPI)
    if width_in * height_in * dpi * dpi > OCR_MAX_PIXELS:
        dpi = math.sqrt(OCR_MAX_PIXELS / (width_in * height_in))
    if dpi < 20:
        return None, None, "page too large to OCR"
    if renderer is None:
        return None, None, "page could not be rendered (no renderer)"
    try:
        image = renderer.render(index, dpi / 72.0)
    except Exception as exc:  # noqa: BLE001
        return None, None, f"page could not be rendered ({type(exc).__name__})"
    try:
        return _ocr(image, budget)
    finally:
        try:
            image.close()
        except Exception:  # noqa: BLE001
            pass


def _pypdf_fallback(data: bytes, doc: ExtractedDocument, error: str) -> None:
    """pdfplumber could not open the file: read what pypdf can, and keep the error."""
    doc.error = error
    try:
        import pypdf

        reader = pypdf.PdfReader(io.BytesIO(data), strict=False)
        if reader.is_encrypted:
            try:
                ok = reader.decrypt("")
            except Exception:  # noqa: BLE001
                ok = 0
            if not ok:
                doc.error = "encrypted PDF (password protected)"
                return
        parts: list[str] = []
        for i, p in enumerate(reader.pages):
            if i >= MAX_PDF_PAGES:
                break
            try:
                parts.append(p.extract_text() or "")
            except Exception:  # noqa: BLE001
                continue
        try:
            doc.pages = len(reader.pages)
        except Exception:  # noqa: BLE001
            pass
        try:
            meta = reader.metadata or {}
            doc.metadata = {str(k).lstrip("/")[:80]: _meta_value(v) for k, v in list(meta.items())[:MAX_META_KEYS]}
        except Exception:  # noqa: BLE001
            pass
        text, flag = _clean("\n\n".join(parts))
        doc.visible_text = _cap(text)
        doc.invisible_chars = flag
    except Exception:  # noqa: BLE001
        pass


# --- Images and OCR -----------------------------------------------------------------------------

def extract_image(data: bytes, name: str = "image", deadline: float | None = None) -> ExtractedDocument:
    """OCR an image attachment (every frame of a multi-page TIFF, up to the OCR cap), in a
    memory-limited child process with a time limit (ARCHITECTURE 7c). Never raises."""
    return _run_isolated("image", data, name, deadline)


def _extract_image_local(data: bytes, name: str = "image", deadline: float | None = None) -> ExtractedDocument:
    """:func:`extract_image` in the current process (the child process runs this)."""
    doc = ExtractedDocument(source=f"image:{name}", kind="image")
    budget = _Deadline(DOC_TIME_BUDGET, deadline)
    if _PILImage is None:
        doc.error = "image support unavailable"
        return doc
    try:
        img = _PILImage.open(io.BytesIO(data))
    except Exception as exc:  # noqa: BLE001
        doc.error = f"unreadable image: {type(exc).__name__}"
        return doc
    try:
        w, h = img.size
        if w <= 0 or h <= 0 or w * h > MAX_IMAGE_PIXELS:
            doc.error = "image too large to read"
            return doc
        frames = int(getattr(img, "n_frames", 1) or 1)
        doc.pages = frames
        if img.format == "GIF":
            frames = 1
        texts: list[str] = []
        confs: list[float] = []
        for i in range(min(frames, MAX_OCR_PAGES)):
            if budget.expired():
                doc.note("time budget reached, the rest of the image was not read")
                doc.error = doc.error or "document only partly read (time limit)"
                break
            try:
                img.seek(i)
                frame = img.copy() if frames > 1 else img
            except Exception:  # noqa: BLE001
                break
            if frame.size[0] * frame.size[1] > MAX_IMAGE_PIXELS:
                doc.note("frame too large, skipped")
                continue
            text, conf, problem = _ocr(frame, budget)
            if problem:
                doc.note(problem)
            if text is not None:
                doc.ocr_used = True
                texts.append(text)
                if conf is not None:
                    confs.append(conf)
        if frames > MAX_OCR_PAGES:
            doc.note(f"only {MAX_OCR_PAGES} frames were OCR'd")
        if not doc.ocr_used and not doc.error:
            doc.error = "image could not be OCR'd"
        text, flag = _clean("\n\n".join(t for t in texts if t.strip()))
        doc.visible_text = _cap(text)
        doc.invisible_chars = flag
        if confs:
            doc.ocr_confidence = round(sum(confs) / len(confs), 1)
        return doc
    except Exception as exc:  # noqa: BLE001 - truncated files, bombs, odd modes
        doc.error = f"unreadable image: {type(exc).__name__}"
        return doc
    finally:
        try:
            img.close()
        except Exception:  # noqa: BLE001
            pass


def _prepare(img: Any) -> Any:
    """Grayscale, flattened on white, scaled into the OCR pixel range."""
    from PIL import Image

    if img.mode in ("RGBA", "LA", "PA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        base = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        base.alpha_composite(rgba)
        img = base
    gray = img.convert("L")
    w, h = gray.size
    if w * h > OCR_MAX_PIXELS:
        scale = math.sqrt(OCR_MAX_PIXELS / (w * h))
        gray = gray.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)
    elif max(w, h) < 1800 and w * h * 4 <= OCR_MAX_PIXELS:
        # Small pictures (screenshots, 150 dpi scans): tesseract reads better at about 300 dpi.
        gray = gray.resize((w * 2, h * 2), Image.LANCZOS)
    return gray


def _variants(gray: Any) -> Iterable[tuple[str, Callable[[], Any]]]:
    from PIL import ImageFilter

    yield "median3", lambda: gray.filter(ImageFilter.MedianFilter(3))
    yield "median5", lambda: gray.filter(ImageFilter.MedianFilter(5))
    yield "raw", lambda: gray


def _ocr(img: Any, budget: _Deadline) -> tuple[str | None, float | None, str | None]:
    """OCR with a few denoising variants; the variant with the best mean word confidence wins.
    Returns (text, confidence, problem note)."""
    try:
        import pytesseract
    except ImportError:
        return None, None, "OCR unavailable"
    try:
        gray = _prepare(img)
    except Exception as exc:  # noqa: BLE001
        return None, None, f"image could not be prepared for OCR ({type(exc).__name__})"
    best: tuple[float, str] | None = None
    problem: str | None = None
    for _name, make in _variants(gray):
        left = budget.left()
        if left <= 1:
            problem = problem or "OCR stopped by the time limit"
            break
        try:
            variant = make()
        except Exception:  # noqa: BLE001
            continue
        with _OCR_SEMAPHORE:
            try:
                data = pytesseract.image_to_data(
                    variant, lang="fra+eng", config="--psm 6",
                    output_type=pytesseract.Output.DICT, timeout=max(1, int(min(OCR_TIMEOUT, left))))
            except RuntimeError:  # pytesseract raises RuntimeError on timeout
                problem = "OCR timed out"
                continue
            except Exception as exc:  # noqa: BLE001 - tesseract missing, bad image
                problem = f"OCR failed ({type(exc).__name__})"
                if "TesseractNotFound" in type(exc).__name__:
                    break
                continue
        text, conf = _text_from_data(data)
        if best is None or conf > best[0]:
            best = (conf, text)
        if conf >= OCR_GOOD_CONFIDENCE:
            break
    if best is None:
        return None, None, problem or "OCR failed"
    return best[1], round(best[0], 1), None


def _text_from_data(data: dict[str, list[Any]]) -> tuple[str, float]:
    """Lines rebuilt from tesseract's word boxes, and the mean confidence weighted by word length."""
    lines: dict[tuple[int, int, int], list[str]] = {}
    order: list[tuple[int, int, int]] = []
    total = 0
    weighted = 0.0
    words = data.get("text", []) or []
    for i, word in enumerate(words):
        word = (word or "").strip()
        if not word:
            continue
        try:
            conf = float(data["conf"][i])
        except (KeyError, IndexError, TypeError, ValueError):
            conf = -1.0
        key = (int(data["block_num"][i]), int(data["par_num"][i]), int(data["line_num"][i]))
        if key not in lines:
            lines[key] = []
            order.append(key)
        lines[key].append(word)
        if conf >= 0:
            total += len(word)
            weighted += conf * len(word)
    text = "\n".join(" ".join(lines[k]) for k in order)
    return text, (weighted / total if total else 0.0)


# --- Process isolation (ARCHITECTURE 7c) ----------------------------------------------------------
#
# PDF and image extraction runs in child processes: a document that needs too much memory (a
# decompression bomb the byte caps above did not catch, a pathological font or image) or too much
# time is killed without touching the main process or the other emails. Children are started with
# ``spawn`` (no copy of the parent's threads or locks), limited with RLIMIT_AS, and reused: a small
# pool of at most ``DOC_WORKERS`` processes, each serving one document at a time. A child that was
# killed, failed, or grew large is replaced.

ISOLATE = True  # tests may turn this off to monkeypatch internals; never off in production
DOC_TIMEOUT = 60.0  # wall-clock seconds per document in a child (the email deadline can shorten it)
DOC_MEMORY_LIMIT = 700 * 1024 * 1024  # RLIMIT_AS of a child (bytes)
DOC_WORKERS = max(1, min(4, int(os.environ.get("DOC_WORKERS", "2") or 2)))
_RESULT_GRACE = 5.0  # seconds after the child's own time budget before it is killed
_WORKER_MAX_JOBS = 200
_WORKER_MAX_RSS_KB = 350 * 1024  # a child that grew past this is replaced after its document
# Module limits handed to the child for each document (so a changed value applies there too).
_LIMIT_NAMES = (
    "MAX_PDF_PAGES", "MAX_OCR_PAGES", "DOC_TIME_BUDGET", "MIN_PAGE_TEXT_CHARS", "MIN_FONT_SIZE",
    "MAX_TEXT_CHARS", "MAX_META_VALUE", "MAX_META_KEYS", "MAX_PAGE_STREAM_BYTES", "MAX_DOC_STREAM_BYTES",
    "MAX_XMP_BYTES", "MAX_RECTS_FOR_BACKGROUND", "MAX_CHARS_PER_PAGE", "MAX_EMBEDDED_IMAGE_PIXELS",
    "MAX_IMAGE_PIXELS", "OCR_MAX_PIXELS", "OCR_DPI", "OCR_TIMEOUT", "OCR_GOOD_CONFIDENCE",
    "MAX_FORM_FIELDS", "MAX_ANNOTATIONS",
)


class _WorkerGone(Exception):
    pass


def _doc_state(doc: ExtractedDocument) -> dict[str, Any]:
    return {f: getattr(doc, f) for f in doc.__dataclass_fields__}


def _worker_entry(read_fd: int, write_fd: int, memory_limit: int) -> None:
    """Entry point of a child process (``python -c``): serve documents over two pipes."""
    from multiprocessing.connection import Connection

    _worker_main(Connection(read_fd, writable=False), Connection(write_fd, readable=False), memory_limit)


def _worker_main(inbox: Any, outbox: Any, memory_limit: int) -> None:
    """Child process loop: one document per request, the answer as plain data."""
    import resource

    try:
        if memory_limit > 0:
            resource.setrlimit(resource.RLIMIT_AS, (memory_limit, memory_limit))
    except Exception:  # noqa: BLE001 - not allowed: the time limit remains
        pass
    try:  # load the heavy modules once, before the first document
        import pypdfium2  # noqa: F401
        import pytesseract  # noqa: F401
    except Exception:  # noqa: BLE001
        pass
    module = globals()
    while True:
        try:
            job = inbox.recv()
        except (EOFError, OSError):
            return
        except BaseException:  # noqa: BLE001 - MemoryError while reading the request
            return
        if job is None:
            return
        try:
            kind, data, name, seconds, limits = job
            for key, value in limits.items():
                if key in _LIMIT_NAMES:
                    module[key] = value
            if _PILImage is not None:
                _PILImage.MAX_IMAGE_PIXELS = module["MAX_IMAGE_PIXELS"]
            deadline = time.monotonic() + max(0.5, float(seconds))
            fn = _extract_pdf_local if kind == "pdf" else _extract_image_local
            answer: tuple[Any, ...] = ("ok", _doc_state(fn(data, name, deadline=deadline)))
        except BaseException as exc:  # noqa: BLE001 - MemoryError included: answer, then exit
            answer = ("failed", type(exc).__name__)
        job = data = None  # noqa: F841
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        try:
            outbox.send(answer + (rss,))
        except BaseException:  # noqa: BLE001 - the answer itself was too large to send
            try:
                outbox.send(("failed", "MemoryError", rss))
            except BaseException:  # noqa: BLE001
                return
        if answer[0] == "failed" and answer[1] == "MemoryError":
            return  # the heap may be damaged: start a fresh child next time


_PACKAGE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_CHILD_CODE = ("import sys; from agent.text_extract import _worker_entry; "
               "_worker_entry(int(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3]))")


class _Worker:
    """One child process (``python -c``, so the parent's main module is never re-run)."""

    def __init__(self) -> None:
        import subprocess
        import sys
        from multiprocessing.connection import Connection

        to_child_r, to_child_w = os.pipe()
        from_child_r, from_child_w = os.pipe()
        env = dict(os.environ)
        env["PYTHONPATH"] = _PACKAGE_ROOT + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        env.setdefault("OMP_THREAD_LIMIT", "1")
        try:
            self.proc = subprocess.Popen(
                [sys.executable, "-c", _CHILD_CODE, str(to_child_r), str(from_child_w), str(DOC_MEMORY_LIMIT)],
                pass_fds=(to_child_r, from_child_w), env=env, cwd=_PACKAGE_ROOT,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, close_fds=True)
        except BaseException:
            for fd in (to_child_r, to_child_w, from_child_r, from_child_w):
                os.close(fd)
            raise
        os.close(to_child_r)
        os.close(from_child_w)
        self.inbox = Connection(from_child_r, writable=False)
        self.outbox = Connection(to_child_w, readable=False)
        self.jobs = 0
        self.healthy = True

    def run(self, job: tuple[Any, ...], timeout: float) -> tuple[Any, ...]:
        self.jobs += 1
        try:
            self.outbox.send(job)
            if not self.inbox.poll(max(0.1, timeout)):
                raise TimeoutError
            answer = self.inbox.recv()
        except TimeoutError:
            self.kill()
            raise
        except (EOFError, OSError) as exc:
            self.kill()
            raise _WorkerGone(type(exc).__name__) from None
        if not isinstance(answer, tuple) or len(answer) < 2:
            self.kill()
            raise _WorkerGone("bad answer")
        rss = answer[-1]
        if (answer[0] != "ok" or self.jobs >= _WORKER_MAX_JOBS
                or (isinstance(rss, int) and rss > _WORKER_MAX_RSS_KB)):
            self.healthy = False
        return answer

    def alive(self) -> bool:
        return self.healthy and self.proc.poll() is None

    def kill(self) -> None:
        self.healthy = False
        try:
            if self.proc.poll() is None:
                self.proc.kill()
            self.proc.wait(2)
        except Exception:  # noqa: BLE001
            pass
        for c in (self.inbox, self.outbox):
            try:
                c.close()
            except Exception:  # noqa: BLE001
                pass

    def stop(self) -> None:
        try:
            self.outbox.send(None)
            self.proc.wait(2)
        except Exception:  # noqa: BLE001
            pass
        self.kill()


class _Pool:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.slots = threading.BoundedSemaphore(DOC_WORKERS)
        self.idle: list[_Worker] = []

    def take(self) -> _Worker:
        with self.lock:
            while self.idle:
                w = self.idle.pop()
                if w.alive():
                    return w
                w.kill()
        return _Worker()

    def give(self, w: _Worker) -> None:
        if not w.alive():
            w.kill()
            return
        with self.lock:
            self.idle.append(w)

    def shutdown(self) -> None:
        with self.lock:
            idle, self.idle = self.idle, []
        for w in idle:
            w.stop()


_POOL = _Pool()


def shutdown_workers() -> None:
    """Stop the idle child processes (they also end with the main process)."""
    _POOL.shutdown()


def _run_isolated(kind: str, data: bytes, name: str, deadline: float | None) -> ExtractedDocument:
    local = _extract_pdf_local if kind == "pdf" else _extract_image_local
    if not ISOLATE:
        return local(data, name, deadline=deadline)
    source = f"{kind}:{name}"

    def left() -> float:
        t = DOC_TIMEOUT
        if deadline is not None:
            t = min(t, deadline - time.monotonic())
        return t

    def failed(message: str) -> ExtractedDocument:
        doc = ExtractedDocument(source=source, kind=kind, error=message)
        doc.note(message)
        return doc

    if left() <= 0:
        return failed("document not read (time limit)")
    wait = None if deadline is None else max(0.0, deadline - time.monotonic())
    if not _POOL.slots.acquire(timeout=wait):
        return failed("document not read (time limit)")
    try:
        budget = left()
        if budget <= 0:
            return failed("document not read (time limit)")
        try:
            worker = _POOL.take()
        except Exception as exc:  # noqa: BLE001 - cannot start a child (pids limit...): read it here
            log.warning("document worker unavailable (%s); reading in process", type(exc).__name__)
            return local(data, name, deadline=time.monotonic() + budget)
        limits = {k: globals()[k] for k in _LIMIT_NAMES}
        # The child stops itself at ``budget`` (and returns what it read); it is killed if it has
        # not answered shortly after.
        try:
            answer = worker.run((kind, bytes(data), name, budget, limits), budget + _RESULT_GRACE)
        except TimeoutError:
            log.warning("document extraction killed after %.0f s", budget + _RESULT_GRACE)
            return failed("document could not be read (time limit, extraction stopped)")
        except _WorkerGone:
            log.warning("document extraction process ended (memory limit or crash)")
            return failed("document could not be read (too much memory, extraction stopped)")
        _POOL.give(worker)
        if answer[0] != "ok":
            if answer[1] == "MemoryError":
                return failed("document could not be read (too much memory)")
            return failed(f"unreadable attachment: {answer[1]}")
        state = answer[1]
        try:
            return ExtractedDocument(**state)
        except TypeError:
            return failed("document could not be read (bad worker answer)")
    finally:
        _POOL.slots.release()
