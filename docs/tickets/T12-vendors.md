# T12 Vendor resolution

Status: reworked after the phase 2 review (pending review)
Depends on: T02, T11

## Goal
Find the sender's vendor in **this company's** vendor list, deterministically, or say unknown.

## Files
`agent/vendors.py`, `tests/test_vendors.py`.

## Interface
`resolve(client, email, extracted, erp) -> (vendor: dict | None, how: str)`.

## Order of evidence
1. VAT / tax id printed on the document equals the vendor's `vat` (normalise: remove spaces,
   upper case).
2. Sender address equals the vendor's `email`, or the sender domain equals the domain of the
   vendor's email.
3. Vendor name: normalised (case, accents, punctuation, legal forms `SA`, `SARL`, `SAS`, `Ltd`,
   `Inc`, `LLC`, `GmbH` removed) exact match with the name at the top of the document or the
   display name.
4. Fuzzy name match only above a high threshold, and only if nothing above contradicts it.

## Rules
- If two kinds of evidence point to different vendors (for example the domain says vendor 1 and
  the VAT says vendor 4): return the VAT match, and add a note so the policy can decide `review`.
- A lookalike domain (`aciers-durand.example` vs `aciers.example`) is not a match.
- Never use another company's vendor list.
- The vendor country gives the date format for T05; the vendor currency is compared with the
  document currency in T13.

## Acceptance
- All 20 samples resolve to the `vendor_id` in `expected.jsonl` (including P006 and P018, which are
  `other`), and P003 resolves to unknown.

## Notes
- Interface: `resolve(client, email, extracted, erp, documents=None) -> (vendor | None, how)`, `how` in
  `vat`, `email`, `domain`, `name`, `fuzzy`, `unknown`. `resolve_ex(...) -> Resolution(vendor, how, notes,
  conflict, lookalike)` for T13; `resolve` appends the notes to `extracted.notes`. `erp` is an ERP client
  (`.vendors(client)` is called for that company only), a vendor list, or `None` (shared client). ERP
  errors propagate so the caller can answer `review` instead of "unknown vendor".
- `documents` (from T04) was added as an optional argument: until T06 fills `vendor_vat` / `vendor_name`,
  the VAT is searched in the visible text of the documents and body (whole token, separators ignored,
  also without the country code). Hidden text is never used to pick a vendor.
- Sender: exact address, else the domain (or a sub-domain) when it belongs to exactly one vendor and is
  not a free-mail domain. `Forwarded-From` (T03) is used as a second sender address.
- Lookalike domains (contains the vendor's label with other parts, edit ratio >= 0.8, same label with
  another TLD, homoglyphs, punycode) never match and veto name/fuzzy matches (`lookalike=True`, note).
- Name: normalised equality (accents, case, punctuation, `S.A.`, legal forms, `&` = `et`) with the
  extracted vendor name, the display name, the first 6 lines of each document (body: after a `---`
  separator), the PDF author. Fuzzy: ratio >= 0.92 and 0.05 ahead of the next vendor.
- Conflicts: VAT beats sender beats name; a note `vendor evidence conflict: ...` is added and
  `conflict=True`. Several vendors' VAT numbers: the sender's is kept if it is one of them, else unknown.
  VAT from a sender that is not the vendor's address or domain gets a note (for T13 to weigh).
- All 20 samples resolve to the expected `vendor_id` (P003 unknown, P006 and P018 resolved by address).

### Rework after the phase 2 review (m7, ARCHITECTURE 7d)
- m7: tax ids are also matched without their country code and scheme (`US-EIN-04-1234567` as
  `EIN: 04-1234567`, `Tax ID #04 1234567`); such a short form needs a tax label before it on the line
  (FR/GB ids without the country code keep working without one).
- 7d: a name match (exact or fuzzy) alone gives `vendor None`, `how "unknown"`, with
  `Resolution.candidate` / `candidate_how` and a note "unknown vendor: the name matches vendor N...".
  A VAT match from a free-mail address, or with an extracted `vendor_name` that is clearly another
  company, sets `conflict=True` with a note. All 20 samples still resolve as expected.
