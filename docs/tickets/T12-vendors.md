# T12 Vendor resolution

Status: todo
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
