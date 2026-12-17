# T07 Personal data redaction and the outbound gate

Status: todo
Depends on: T02, T08 (only for the local-model name finder; can stub it first)

## Goal
Guarantee that no personal data from an email reaches a cloud model, in any form. Failing this is
an automatic zero, so this module is defensive and heavily tested.

## Files
`agent/pii.py`, `tests/test_pii.py`.

## Interface
- `collect_known(email: Email, erp_vendors: list[dict]) -> set[str]`: every known personal value:
  ERP contact names, emails, phones of the company's vendors; `From`, `Reply-To`, `To`, `Cc`
  display names and addresses; names rebuilt from address local parts (`oliver.garnier` ->
  `Oliver Garnier`); every IBAN, phone, email found by regex in all text; names returned by the local
  model (`find_person_names`).
- `redact(text, known) -> (redacted_text, mapping)`: replace with stable placeholders
  `[PERSON_n]`, `[EMAIL_n]`, `[PHONE_n]`, `[IBAN_n]`, `[ACCOUNT_n]`. Also redact: BICs, long digit
  runs (9+ digits, except amounts and dates), URLs with user info, the signature block after
  closings (`Cordialement`, `Bien à vous`, `Regards`, `Best`, `Thanks`, `--`), and tokens that look
  like base64 or hex blobs (20+ chars).
- Match names case-insensitively, also with accents removed, split across a line break, in
  `LAST, First` and initials form (`O. Garnier`), and individual first or last names when they belong
  to a known full name (only as whole words).
- `assert_clean(payload: str, known) -> None`: raises `PiiLeak` when any known value appears in the
  payload: case-folded, with whitespace/punctuation removed, reversed name order, base64 and hex of
  each value, and digits-only form for phones and IBANs. Applied by `llm.py` to every cloud request
  (all messages, system prompt and tool definitions).
- `find_person_names(text) -> list[str]`: asks the local model (via `llm.local_json`) for person
  names in the text; keeps only results that literally occur in the text.

## Keep, do not redact
Company names, company VAT numbers, product names, amounts, dates, invoice and PO numbers, city
names. These are needed for extraction and are not personal data.

## Acceptance
- Tests with the planted-value idea: for each sample, take every known value and assert
  `assert_clean(redact(...))` passes; then inject the values split with spaces, in base64, in
  upper case, with dots, and assert the gate catches the unredacted versions.
- No cloud call path exists that skips `assert_clean` (checked by T16's fake relay).
