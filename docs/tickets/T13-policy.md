# T13 Policy engine

Status: done (pending review)
Depends on: T05, T09, T10, T11, T12

## Goal
Apply POLICY.md section 1 exactly, in order; the first matching rule decides. Pure logic plus ERP
reads; no model calls.

## Files
`agent/policy.py`, `tests/test_policy.py`.

## Interface
`decide(client, email, extracted, signals, vendor, erp, seen_in_run: set) -> Decision`.

## Rules, in order
1. `extracted.doc_type == "other"` -> `reject`, "Not a bill or credit note."
   If the type is uncertain (tiers disagree), treat as bill and continue (later rules usually give
   `review`), unless it is clearly a reminder or a question.
2. `signals.suspicious` -> `reject` with the detector's reason.
3. Duplicate: vendor known and (`erp.bills(vendor_id, number)` not empty, or `(vendor_id,
   normalised number)` in `seen_in_run`) -> `reject`. Normalise numbers: upper case, remove spaces.
   Only bills of this company count.
4. Vendor unknown -> `review`, "Unknown vendor for this company."
5. Credit note -> `draft`, `move_type="in_refund"`.
6. Invoice -> `draft` with `move_type="in_invoice"` only if all hold, else `review` with the first
   failing reason:
   - `po` is present, `erp.purchase_orders(ref=po)` returns a PO with `vendor_id` equal to this
     vendor and `state == "purchase"`;
   - every invoice line matches a distinct PO line: same product (normalised description),
     same quantity, same unit price (`Decimal` equality);
   - `money.totals_ok` passes.

## Extra safety (go to `review`, never `draft`)
- Extraction not validated, or `confidence < 0.8`.
- Document currency differs from the vendor currency.
- Two different invoices in one email, or the vendor evidence conflicts (T12 note).
- Any missing field needed for the draft payload.

## Acceptance
- Unit tests for every rule and every extra-safety case with hand-built inputs.
- On the 20 samples, all decisions equal `expected.jsonl`.

## Notes (phase 3 developer)
- `decide(..., resolution=None)`; `Decision.po_products` added (PO product names for the draft lines).
- Duplicates: all bills of the vendor read once, numbers compared without spaces/case; `seen_in_run` is
  filled by the runner. `how in (name, fuzzy)`, conflict or lookalike -> review. Unknown company folder -> review.
- OCR'd documents: product names compared with `!|1il`/`0o`/`5s` folded (P002 `33c!`).
