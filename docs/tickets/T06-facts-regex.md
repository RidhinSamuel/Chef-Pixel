# T06 Tier 1 extraction: regex and table parsing

Status: done (pending review)
Depends on: T04, T05

## Goal
Extract an `ExtractedDoc` from local text without any model, for as many emails as possible,
generically (French and English, many layouts).

## Files
`agent/facts.py`, `tests/test_facts.py`.

## Interface
`extract_facts(email: Email, docs: list[Document]) -> ExtractedDoc` with `tier="regex"`.

## Requirements
- Choose the main document: a PDF or image whose text looks like an invoice, else the body. If two
  documents each look like a different invoice, note it (`notes`) so policy returns `review`.
- `doc_type`: keywords `facture`, `invoice`, `bill` -> invoice; `avoir`, `credit note`,
  `note de crédit` -> credit_note; reminders (`relance`, `reminder`, `overdue`, `impayée`) without a
  new invoice document, newsletters, questions -> other.
- Invoice number: label-based (`Facture n°`, `FACTURE No.`, `Invoice`, `INVOICE`, `Avoir`,
  `Invoice number`), never take the PO ref or a VAT number.
- PO: label-based (`commande`, `bon de commande`, `PO`, `Order reference`, `Your order`) plus any
  token matching the PO refs of the vendor in the ERP when that is known (passed in later by the
  runner; keep a hook `known_po_refs`).
- Dates: labelled issue date and due date (`Date`, `du`, `Invoice date`, `Echeance`, `A regler
  avant`, `Payment due`, `Due date`). Return raw strings plus parsed values (country applied later
  when the vendor is known, see T15).
- Lines: parse rows split by `|`, `;`, tabs or 2+ spaces, and the "numbered block" layout
  (`1. Item` then `Quantity: 3 Unit price: 6.175 Line total: $18.53`). A row is a line when it has
  a description, a quantity, a unit price and optionally a total.
- Totals: labelled (`Total HT`, `Sous-total HT`, `Net amount`, `Sub-total`, `TVA 20%`, `VAT`,
  `Tax`, `Total TTC`, `TOTAL`, `Amount due`). Tax rate from `TVA 20%`/`VAT 0%`/`Tax (0%)`.
- IBANs: every IBAN-shaped token (validate with the mod-97 check), spaces removed.
- Vendor hints: VAT/tax id (`FR\d{11}`, `GB\d{9}`, `US-EIN-...`, other EU formats), sender domain,
  the first lines of the document.
- `confidence`: 1.0 when `validate.py` (T09) passes on this result, else lower.

## Acceptance
- On the 18 sample bills, tier 1 alone produces correct fields for at least 14; the rest are left to
  tier 2. Measure with `eval/score.py`.
- Tests with layouts that are not in the samples (write at least 5 synthetic texts).

## Notes (from the phase 1 review)
- `parse_price("17,835")` returns `None` without a hint: always pass the document's number format
  (`hint="fr"` for French documents), detected per document.
- `money.totals_ok(doc, rate=None)` never infers a rate from the tax: set `doc.tax_rate` to the single
  rate printed on the document, or pass `rate` explicitly.

## Notes (phase 3 developer)
- `extract_facts(email, docs, known_po_refs=None, country=None)`, `tier="regex"`. The runner calls it twice: once
  blind, then with the vendor's confirmed PO refs and country once the vendor is known.
- Number format: no hint first, then the document's hint (`number_hint`); for line cells every reading is tried
  and the one where qty x price = printed line total wins (handles `4.785` prices next to `1 047,50` totals).
- OCR'd documents: PO refs folded O/0, I/l/1, S/5 against the vendor's confirmed POs (unique match only).
- Added `ExtractedDoc` fields (defaults): `validated`, `problems`, `main_source`, `ocr_used`, `*_date_raw`,
  `instructions_seen`, `multiple_invoices`, `unreadable_documents`.
- Samples: 20/20 correct fields at tier 1 alone; 6 synthetic layouts in tests (tabs, 2+ spaces, inline `x`,
  credit note, label/value on next line, mixed rates).
