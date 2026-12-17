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

### Rework after the phase 1 review (findings 5, 6, 9, 10, 11)
- CSS is parsed in one linear pass over the braces (no rescanning regex); comments are removed with
  a linear scan. Rules are bucketed by the key of their rightmost compound selector (id, class,
  attribute, tag, `*`) as browsers do; per element only its own buckets are read, combinators and
  pseudo-classes are confirmed with soupsieve within a budget (200,000 checks or 1 s per document),
  past which a rule applies on its rightmost compound alone (over-matching = more text treated as
  hidden, the safe side). `:hover`/`:focus`-style rules and pseudo-elements are ignored for hiding
  (`content:` strings still go to hidden text). Measured: 10 x 200 KB style blocks 0.04 s; 5,000
  descendant rules over 80,000 elements about 2.3 s; a 2 MB plain HTML part about 1.9 s.
- Global cap: 4 M characters of HTML analysed per email (all parts); HTML beyond it is not analysed
  and its tag-stripped text goes to `html_hidden_text`, with a note in `errors`.
- Colour hiding is now contrast-based (WCAG ratio < 1.4 between text and effective background),
  with the background inherited from `background`/`background-color`/`bgcolor` and blended alpha:
  catches `#eee` on white, black on `#000`, `bgcolor` + `<font color>`; white text on a dark
  background is visible (the false positive is gone). Also: CSS custom properties (`var(--x)`),
  attribute and pseudo-class selectors, `font-size` up to 3 px / 2.5 pt / 0.2 em / 20 %, the `font`
  shorthand (`font:0/0 a`), `clip-path: inset(>=50%)`, `circle(0)`, `mso-hide:all`, `zoom`,
  `-webkit-text-fill-color`, closed `<details>` (all but the first `<summary>`).
- Zero-width and other invisible characters (`agent.normalize.strip_invisible`, shared helper) are
  removed from the subject, headers, names, bodies, HTML text and attachment names;
  `Email.invisible_chars` records that some were present (for T10).
- Raw 8-bit (UTF-8 or cp1252) header bytes are decoded properly (they came back as surrogate
  escapes).
- A `multipart/*` part the parser cannot split (no boundary) is read as a plain body, with a note.
- uuencoded (`begin 644 name`) and `begin-base64` files inside plain bodies become attachments; the
  block is replaced by `[uuencoded attachment: name]` in `text_body`. Invalid blocks stay as text.
- Error notes are recorded once each (at most 50). An unknown company folder is noted.
- Not changed: peak memory for a 40 MB email (about 234 MB measured by the tester) is unchanged.
