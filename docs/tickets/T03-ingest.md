# T03 Email ingestion

Status: done (pending review)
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

## Notes
- `Email.date` is the raw Date header; `reply_to` and `to` are comma-separated lower-case addresses.
- Forwarded emails: a `---------- Forwarded message ----------` block (From/Date/Subject/To) is added
  to `text_body` before the inner body, and `headers["Forwarded-From"]` holds the first inner sender.
  Base64-encoded `message/rfc822` parts are decoded too.
- Hidden HTML also collects comments, `<title>`/`<script>`/`<noscript>`/`<template>` text, CSS
  `content:"..."` strings, `<meta name content>`, `<img alt>`, `<input type=hidden value>`, and elements
  hidden by simple `<style>` class/id/tag rules, off-screen positioning, same colour as background.
- Size caps: 40 MB per email, 300 MIME parts, 50 attachments, 25 MB per attachment, 1 M characters per
  body kind; anything cut is noted in `Email.errors`. Attachment names cannot contain `/` or `\`.
