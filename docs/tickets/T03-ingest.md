# T03 Email ingestion

Status: todo
Depends on: T02

## Goal
Turn every `.eml` under `INBOX_DIR/<client>/` into an `Email`, robustly.

## Files
`agent/ingest.py`, `tests/test_ingest.py`.

## Interface
- `list_emails(inbox_dir) -> list[tuple[client, path]]` sorted by `(client, id)`; client = folder
  name; ignore non-`.eml` files and unknown folders are still processed (client = folder name).
- `parse_email(client, path) -> Email`; `id` = file name without `.eml`.

## Requirements
- Use `email` with `policy.default`. Decode any charset, quoted-printable, base64; on decode errors
  use `errors="replace"`, never raise.
- Bodies: collect all `text/plain` parts into `text_body`. For `text/html`, split into visible text
  and hidden text (elements with `display:none`, `visibility:hidden`, `font-size:0/1px`, white or
  near-white colour, `opacity:0`, HTML comments) using BeautifulSoup. Hidden text matters for
  security (T10).
- Attachments: every non-body part with a filename or a non-text type, including nested
  `message/rfc822` (forwarded emails: recurse and merge their bodies and attachments).
- Keep raw headers (`Subject`, `From`, `Reply-To`, `To`, `Date`, `Return-Path`).
- Never crash on one email: return an `Email` with what could be read.

## Acceptance
- All 20 samples parse; P015 has its invoice in `text_body`; others have one PDF attachment.
- Tests for: HTML-only email with a hidden div, a forwarded email with an attachment inside,
  a broken charset.
