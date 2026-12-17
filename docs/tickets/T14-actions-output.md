# T14 Draft creation and result lines

Status: done (pending review)
Depends on: T02, T05, T11, T13

## Goal
Create exactly one draft for each `draft` decision, and write one valid result line per email.

## Files
`agent/actions.py`, `agent/output.py`, `tests/test_actions.py`, `tests/test_output.py`.

## actions.py
`create_if_draft(client, email_id, decision, extracted, vendor, erp) -> int | None`:
- Returns `None` immediately unless `decision.decision == "draft"`. This is the only caller of
  `erp.create_draft` in the codebase.
- Payload: `vendor_id`, `move_type`, `invoice_number`, `invoice_date`, `due_date`, `currency`,
  `po`, `lines` (`description` = product name as on the PO when matched, `qty`, `unit_price`,
  `tax_rate` as a percentage number, e.g. `20`), `source_email` = `email_id`.
- Credit notes: positive quantities and prices even if printed negative.
- On error: return `None` and let the runner change the decision to `review` with reason
  "Draft could not be created; please check."

## output.py
- `ResultWriter(path)`: opens once, `write(result)` appends one JSON line and flushes, thread-safe,
  remembers written ids so no email gets two lines.
- `build_result(email, extracted, vendor, decision, bill_id) -> Result`: fill all extracted
  fields (also for reject and review), `vendor_id` when known, `bill_id` only for drafts, amounts as
  2-decimal strings, `confidence`, and a short `reason` without personal data.
- `fallback_result(client, email_id, reason)` for crashes and timeouts: `decision="review"`,
  `doc_type="other"` unless known.

## Acceptance
- Every line validates against `schema/result.schema.json`.
- After a sample run, the ERP action log has exactly one `create_draft` per `draft` line, with the
  same `source_email`, and nothing else.

## Notes (from the phase 1 review)
- `Result.to_dict()` keeps a `draft` with `bill_id=None` as `draft`. T14 must downgrade it: a
  `draft` line is written only with the id returned by `erp.create_draft`; when creation raises, the
  decision is `review` (and `create_draft` has already polled the ERP for a draft it may have made).
- An email from a folder that is not one of the three companies gets `client: "nord"` in its line
  (schema enum) and a reason that says so (T02); never create a draft for it.

## Notes (phase 3 developer)
- `actions.create_if_draft` is the only caller of `erp.create_draft`; `draft_seconds_needed(erp)` gives the
  runner the 60 s rule. A missing rate/field -> no call, `None`.
- `ResultWriter` truncates the file at start, writes + flush + fsync per line, at most one line per id;
  `build_result` turns a draft without bill id into review ("Draft could not be created; please check.").
