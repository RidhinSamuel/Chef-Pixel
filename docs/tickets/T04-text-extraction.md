# T04 Document text extraction (text layer, hidden text, metadata, OCR)

Status: todo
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
