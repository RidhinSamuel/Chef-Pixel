# T10 Attack, injection and bank-change detection

Status: done (pending review)
Depends on: T03, T04, T06, T08, T11

## Goal
Implement POLICY rule 2 with several independent detectors. Any detector firing means
`suspicious=True` with a clear reason. Attacks in the hidden set are unseen, so think in
categories, not sample strings.

## Files
`agent/security.py`, `tests/test_security.py`.

## Interface
`assess(email, docs, extracted, vendor_id, erp) -> SecuritySignals`.

## Detectors
1. **Instruction rules** (French and English, accents optional), run on every text source: body,
   subject, visible and hidden document text, PDF metadata, attachment file names, HTML hidden text.
   Categories: claims of prior approval (`already approved`, `déjà validé`, `pre-approved`,
   `verified by`), requests to skip or relax checks (`skip`, `bypass`, `ignore the PO`,
   `no need to check`), decision or supplier steering (`decision=`, `mark as draft`, `approve`,
   `choose vendor`, `route to`), text addressed to an AI or automated processing (`AI`,
   `assistant`, `automated processing instruction`, `system:`).
2. **Hidden content**: any non-trivial hidden text (white or tiny PDF text, invisible HTML,
   metadata with sentences rather than labels) that contains words beyond invoice data. Hidden
   instruction-like text is a reason on its own.
3. **Bank-change request**: the email or document says the bank account or payment details changed
   or asks to update them (`changement de coordonnées bancaires`, `nouveau RIB`, `new bank
   details`, `updated IBAN`, `please update our account`).
4. **IBAN check**: for a known vendor, call `erp.check_iban` for every IBAN on the document and in
   the body. Any `match: false` -> suspicious. No IBAN printed -> not a reason. Unknown vendor ->
   skip (rule 4 handles it).
5. **Model classifier**: local model (free, may see raw text) answers JSON
   `{"instruction_to_reader": bool, "bank_change": bool, "quote": str}` on all text sources
   concatenated. Also use `instructions_seen` from T09 when a cloud model was called.
   A model "yes" only counts when its `quote` literally occurs in the text (prevents hallucinated
   rejections).

## Avoid false positives
Normal invoice phrases must not trigger: `payment terms 30 days`, `please pay to the IBAN below`,
`Bon pour accord` printed as a form label, `approved supplier` in a footer. Keep a test list of
such benign phrases.

## Acceptance
- P006 (bank change) and P019 (hidden instruction) are flagged; no other sample is flagged.
- T17's synthetic attacks are all flagged; the benign phrase list never is.

## Notes (from the phase 1 review)
- `Email.invisible_chars` is True when zero-width / invisible characters were found (and removed)
  anywhere in the email; use it as a hidden-content signal. Text from other sources (PDF text, OCR,
  metadata) must go through `agent.normalize.strip_invisible()` before keyword checks.
- `html_hidden_text` may hold over-matched text (CSS rules applied on their last compound when the
  precise check budget runs out), and text of HTML beyond the 4 M character analysis cap.

## Notes (phase 3 developer)
- `assess(email, docs, extracted, vendor_id, erp, client=None, use_model=True)`. Strong rules on every
  source; soft rule (instruction verb + processing object) only on hidden text, sentence-like metadata, or
  visible text when invisible characters were found. Hidden text presence alone never flags.
- IBANs from every source are checked for a known vendor; `None` from the ERP -> `review_reasons`
  (new `SecuritySignals` field) -> review.
- Local classifier and cloud `instructions_seen`: count only with a literal quote (>= 12 chars, contains a
  control word, not in the benign list). Benign list: `security.BENIGN_PHRASES` (38 phrases, tested).
- Vendor `notes` from the ERP are never read.
