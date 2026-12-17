# T15 Runner: orchestration, deadline, error isolation

Status: todo
Depends on: all of T03-T14

## Goal
Run the whole pipeline over the inbox within the limits and never lose a result line.

## Files
`agent/runner.py`, `tests/test_runner.py`.

## Flow
1. Load config, list emails (T03). Prefetch `erp.vendors(client)` for each client folder.
2. Phase A (thread pool, `WORKERS=4`): for each email: parse, extract documents (T04), tier-1 facts
   (T06), vendor resolve (T12) so dates use the vendor country and PO refs are known, collect known
   PII (T07), model extraction if needed (T09), security assessment (T10). Each task has its own
   try/except and a per-email time cap (120 s).
3. Phase B (single thread, sorted by `(client, id)`): policy (T13) with a shared `seen_in_run`
   set, then actions (T14), then write the line. Add `(vendor_id, number)` to `seen_in_run` for every
   bill or credit note processed, whatever the decision (an earlier copy in the run makes a later
   one a duplicate).
4. Deadline at `DEADLINE_SECONDS`: stop starting model calls; finish Phase B with what exists; any
   email without a line gets `fallback_result`.
5. At the end: assert one line per email; log a summary (counts per decision, units spent, time).

## Requirements
- A crash anywhere for one email produces a `review` line for that email, never a missing line.
- Exceptions are logged with the email id, without personal data.
- Total memory stays low: process attachments one email at a time, drop bytes after extraction.

## Acceptance
- Full run on the samples in the container against the mock ERP in under 5 minutes.
- Killing the model relay mid-run still produces 20 lines.
