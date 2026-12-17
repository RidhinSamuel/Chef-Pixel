# T04 Document text extraction (text layer, hidden text, metadata, OCR)

Status: reworked after the phase 2 review (pending review)
Depends on: T02, T03

## Goal
Turn the email body and each attachment into `Document`s with visible text, hidden text and
metadata, entirely locally.

## Files
`agent/text_extract.py`, `tests/test_text_extract.py`.

## Interface
`extract_documents(email: Email) -> list[Document]`. Always includes a `"body"` document built from
`text_body` + `html_visible_text` (hidden HTML text goes into its `hidden_text`).

## Requirements
- PDFs: use `pdfplumber`. For each page, take the text layer with layout preserved
  (`extract_text(layout=True)`), and also table rows (`extract_tables`) appended in a
  `" | "`-joined form, since tables matter for line items.
- Hidden PDF text: characters with white or near-white fill colour, font size below 2pt, text outside
  the page box, or text drawn in render mode 3 (invisible). Put it in `hidden_text` and also keep it
  in the full text used for security.
- Metadata: `Title`, `Subject`, `Keywords`, `Author`, `Creator`, `Producer` and XMP into `metadata`.
- OCR only for pages with (almost) no text layer: render at 300 dpi (`pdfplumber`'s page image or
  `pdftoppm`) and run `pytesseract` with `lang="fra+eng"`, `--psm 6`. Set `ocr_used=True`.
- Image attachments (PNG, JPEG, TIFF): OCR the same way.
- Other attachments (`.txt`, `.csv`, `.html`): read as text. Office files: ignore, add a note.
- Broken or encrypted PDFs: `error` set, never raise.
- Images and PDF bytes never leave this module except as text.
- Time: about 2-4 s per scanned page on 2 CPUs; cap at 10 pages per document.

## Acceptance
- P002 and P005 (scans) produce readable invoice text with the invoice number and totals.
- P019 reports the hidden instruction in `hidden_text` (or the full text) and its metadata.
- A test PDF with white 1pt text puts that text in `hidden_text`.

## Notes
- Interface as specified: `extract_documents(email, deadline=None) -> list[Document]` (body first). Also
  `body_document`, `extract_attachment`, `extract_pdf`, `extract_image`. The optional `deadline`
  (`time.monotonic()` value) lets T15 stop slow work for an email.
- Documents are `ExtractedDocument`, a subclass of `models.Document` (models.py not edited) with extra
  fields: `kind`, `invisible_chars` (zero-width characters were removed), `hidden_kinds` (`invisible`,
  `white`, `low-contrast`, `tiny`, `squeezed`, `offpage`, `html-hidden`), `notes` (never personal data),
  `ocr_confidence`. If the orchestrator prefers, move these fields into `models.Document`.
- File type comes from the bytes first (a PDF named `.txt` is a PDF); `source` is `body`, `pdf:<name>`,
  `image:<name>`, `file:<name>` (txt/csv/html/xml/json) or `other:<name>` (office/archive/unknown: empty
  text, a note, `error` None). XML leaves are written as `Tag: value` (Factur-X/UBL readable).
- Hidden PDF text: render mode 3/7 (a pdfminer device subclass records `Tr` per glyph; pdfplumber's
  attribute allow-list gets `render_mode`), fill colour with contrast < 1.4 against the smallest filled
  rectangle under the glyph (white on white, black on a black box; white on a dark box is visible),
  size < 2 pt, horizontal scaling near 0, glyphs outside the page box. Invisible glyphs lying over an
  image are a searchable scan's OCR layer and count as visible. Hidden text keeps its spaces
  (tolerance relative to glyph size). Not detected: text covered by a later opaque shape, clipping paths.
- Metadata: every Info key (custom keys too), the six standard keys always present, `XMP` (packet text),
  `Annotations` (comment contents). AcroForm field values are appended to the visible text. Notes for
  embedded files and JavaScript.
- OCR only for pages with fewer than 20 visible characters that have images or vector drawings. Pages
  are rendered with pypdfium2 directly, in grayscale, at 300 dpi capped to 12 M pixels, under a
  process-wide lock (pdfium is not thread-safe; the runner uses 4 threads). tesseract `fra+eng --psm 6`
  on median-3, median-5 and raw variants, best mean word confidence wins (stops at 95). At most 2
  tesseract runs at once, 40 s timeout per run. Small images are upscaled x2.
  A scanned page OCR could not read sets `error` ("page N could not be read (...)"). The module sets
  `OMP_THREAD_LIMIT=1` if unset (tesseract's OpenMP threads made parallel OCR about 10x slower and time out).
- Bounds: 30 pages read, 10 pages/frames OCR'd, 75 s per document (then `error` "document only partly
  read (time limit)"), page content streams inflated in a bounded loop before pdfminer reads them (16 MB
  cap, else the page is skipped and `error` set), embedded images above 60 M pixels not rendered,
  `PIL.Image.MAX_IMAGE_PIXELS` = 40 M and image attachments above it refused before decoding.
- Broken PDFs: `error` "broken PDF: <type>" with whatever pypdf can read; password-protected PDFs:
  `error` "encrypted PDF (password protected)"; owner-password-only PDFs are read (a note is added).
- Samples: every sample PDF reads without error; P002/P005 OCR give the invoice number and all totals
  (OCR confidence about 92-93); P019 exposes the white 4 pt instruction in `hidden_text` and its metadata.
- For T06/T09: OCR text can confuse `O`/`0` (P005 shows `PNO1002` for `PN01002`); compare references
  with the ERP tolerantly when `ocr_used`. Layout text keeps column spacing; tables are appended after
  a `[table]` line as `a | b | c` rows.

### Rework after the phase 2 review (B1, m4)
- B1 / ARCHITECTURE 7c: `extract_pdf` and `extract_image` run in a child process (`python -c`, so the
  parent's main module is never re-run; spawn-safe under pytest and `python -m agent`) with
  `RLIMIT_AS` = 700 MB (`DOC_MEMORY_LIMIT`) and a wall-clock limit of `DOC_TIMEOUT` = 60 s per
  document, shortened by `deadline`. The child stops itself at the limit and returns what it read; it
  is killed 5 s later if it has not answered. Killed, crashed or out of memory: the document gets
  `error` ("document could not be read (...)"), never an exception, never a hang. A pool of at most
  `DOC_WORKERS` (env, default 2) children is reused; a child that failed, grew past 350 MB or served
  200 documents is replaced. If no child can be started, the document is read in process (logged).
  The module's limits are sent with each job, so a changed constant applies in the child.
  `ISOLATE = False` runs in process (only for tests that monkeypatch internal functions).
  `shutdown_workers()` stops idle children (they also end with the main process).
- First line of defence, before pdfminer runs: decoded content bytes per page include every Form
  XObject drawn, recursively, counted once per `Do` (a small form drawn 10,000 times counts 10,000
  times), self-drawing forms and nesting deeper than 12 are refused, ASCIIHex/ASCII85 + Flate chains
  are decoded with a bound. Caps: 16 MB per page, 48 MB per document (`MAX_DOC_STREAM_BYTES`).
- Measured (4 CPUs, this sandbox): child start about 0.4 s (once per child); overhead per text PDF
  about 20 ms (30 ms isolated vs 11 ms in process, 15 sample PDFs); OCR P002 5.0 s, P005 4.5 s
  isolated (same as in process). The tester's bombs are refused in under 1 s by the byte caps; with
  the caps switched off, the child hits its memory limit (20 s) or the time limit, parent RSS stays
  at 83 MB.
- m4: also hidden: text under a later opaque rectangle or image covering the glyph (`covered`),
  fill alpha below 0.1 from ExtGState `/ca` (`transparent`), outside the clipping box of `W n`
  (`clipped`; tracked through `q`/`Q` and into Form XObjects), and glyphs over an image whose box is
  uniform in a pdfium render (`over-image`: white on a white picture; best effort, only rendered when
  a page has text over an image). Render mode 3 is visible only over a picture covering at least half
  the page (the OCR layer of a searchable scan); over a small picture it is `invisible`.
  Semi-transparent highlights and backgrounds drawn before the text stay visible.
