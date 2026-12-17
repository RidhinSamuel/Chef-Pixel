# T07 Personal data redaction and the outbound gate

Status: reworked after the phase 2 review (pending review)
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

## Notes
- Interface: `collect_known(email, erp_vendors, documents=None, use_local_model=True) -> Known` (a
  `set[str]` subclass that also carries the words of company names), `redact(text, known, mapping=None)
  -> (text, mapping)` (pass the mapping back for stable placeholders across the texts of one email),
  `assert_clean(payload, known)`, `scan(payload, known) -> [(kind, form)]`, `find_person_names(text,
  exclude_words=())`, `unredact(text, mapping)` (local use only, e.g. a model answer `[IBAN_1]`).
- Recommendation for T15: pass the vendors of all three companies to `collect_known` (redaction only;
  a vendor of another company can still write), and the extracted documents.
- Redaction works on a folded view (case, accents, homoglyphs, zero-width removed) and a compact view
  (punctuation/spaces/line breaks removed) mapped back to the original offsets, so `GARNIER, Oliver`,
  `O. Garnier`, `Gar-\nnier`, `G a r n i e r`, Cyrillic `Gаrnier` and full-width forms are found. Name parts
  (3+ letters, not a company-name word, not an invoice word) are redacted as whole words: a contact named
  `Claire Blanc` also redacts the word `blanc` in a product description (safe side, small extraction cost).
- Patterns: emails (also `x (at) y (dot) z`), URLs with user info, IBANs (country length table, groups,
  one line break allowed, `IBAN`/`RIB`/`compte` labels), BIC after a label (or a bare BIC with a digit
  in the branch part), labelled account numbers, phones (international, national `0x`, US, labelled),
  standalone digit runs of 9+ and 4-4-4 groups (kept when a business label such as `Order`, `SIRET`,
  `Facture`, `PO` precedes them on the line), base64/hex blobs of 20+ characters, signature blocks after
  closings (until a blank line, a separator or an invoice word; max 8 lines).
- The gate searches the exact request body in the relay's forms (eval/fake_relay.py): raw, URL-decoded,
  HTML-unescaped, JSON-unescaped, JSON strings and values-only views; folded, despaced, compact,
  digits-only; name parts as whole words, reversed names, phone national forms, IBAN digit tails, BBAN
  digits and 8-character partial windows, personal email local parts; base64/hex (unaligned, URL-safe,
  UTF-16, two levels). It also refuses any email address, IBAN or `+` phone number in clear, known or
  not. Any internal error is treated as a leak. Messages never contain the value.
- Tests: for every sample, the redacted texts (visible, hidden, metadata, subject) pass our gate AND the
  independent `fake_relay.LeakScanner` (107 planted values), and every independently listed value
  (headers, seed contacts/emails/phones/IBANs, signature names, patterns) is in `collect_known`. Each
  known value of each sample is caught in 12+ disguises; the seed values in 25-30 disguises each.

### Rework after the phase 2 review (ARCHITECTURE 7b, M1, M2, m1, m2, m3)
- 7b: `mask_for_cloud(text, known, mapping=None) -> (masked, mapping)` and `unmask(value, mapping)`
  (strings, lists and dicts). Typed redaction (`redact`) runs first; then every alphabetic word not in
  `agent/vocab.py` (about 700 French/English invoice words, months, units, currencies, function words;
  common first names removed) becomes a stable `[Wn]`. Kept: numbers, amounts, dates, punctuation,
  currency, `%`, and tokens with a digit whose letter runs are at most 3 letters or vocabulary words
  (`F2026-77`, `PO-4500012345`, `FR36345678908`, `18mm`); IBAN shapes and tokens such as `jdupont75`
  are masked. Fails closed (an error returns `""`). Tested on all 20 samples, with the known values
  and with nothing known: the fake relay's `LeakScanner` finds nothing, every number of the redacted
  text survives, labels and totals stay readable.
- M1: also collected without the local model: forwarded/quoted header lines in bodies (`De :`,
  `From:`, `À :`, `Cc:`, `Envoyé par`...), greeting names (`Dear Ngozi,`), the 1-3 lines before a
  phone/email line, capitalised runs in attachment file names.
- M2: the local name finder reads the whole text (overlapping 6,000-character chunks, 300 overlap, up
  to 200,000 characters), each document once (no duplicated body), only name-bearing headers.
- m1: particles (`Le`, `De`, `van`...) inside a name are kept in it. m2: `x at y dot z` emails.
  A bare BIC without digits is still not redacted (not personal data in POLICY).
- m3: "<first name> <Capitalised>" pairs are ignored on lines with amounts, when a third capitalised
  word or a digit follows, or when the second word is an invoice word; names found only this way are
  `Known.weak`: redacted as a whole, never word by word (also in the gate). Numbers after a business
  label on the line, or in a cell under one on the line above, are neither phones nor accounts;
  4-digit groups need four groups to count as an account.
