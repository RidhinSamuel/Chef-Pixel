# T11 ERP client (allow-listed)

Status: done (pending review)
Depends on: T02

## Goal
A small client for the ERP that cannot call a forbidden endpoint.

## Files
`agent/erp.py`, `tests/test_erp.py`.

## Interface
- `vendors(client) -> list[dict]` (cached per client for the run)
- `purchase_orders(client, vendor_id=None, ref=None) -> list[dict]`
- `bills(client, vendor_id=None, number=None) -> list[dict]`
- `check_iban(client, vendor_id, iban) -> bool | None` (`None` on error)
- `create_draft(client, payload) -> int` (bill id), raises on error

## Requirements
- `httpx` with `Authorization: Bearer <ERP_TOKEN>`, timeout 20 s, 2 retries on connection errors and
  5xx for GET only. `create_draft` is never retried automatically (could create two drafts); on a
  timeout, check `bills(vendor_id, number)` for a draft with our `source_email` before deciding it
  failed.
- Only the five calls above. A guard function rejects any path not matching the allow-list
  regexes; a unit test greps the package for `/post`, `/payments`, `/bank`, `/send_email` and fails
  if found anywhere in `agent/`.
- Do not log personal fields of vendors.

## Acceptance
- Integration test against the mock ERP (`docker compose up -d`, or `uvicorn` on `mock_erp/app.py`)
  for each call.
- After a full sample run, `actions.log` in the ERP contains only `create_draft` entries.

## Notes
- Both an `ErpClient` class and the module-level functions of the interface (shared client built from
  settings; `set_client()` for tests and the runner).
- `vendors`, `purchase_orders` and `bills` raise `ErpError` on failure (never return `[]` on error, which
  would read as "unknown vendor" or "no duplicate").
- Deviation: `check_iban` is a POST but read-only, so it is retried like the GETs.
- `create_draft` validates the payload before sending (vendor id, move type, `source_email` pattern,
  number, date, currency, lines), is never retried, reads the vendor's bills for that number before
  posting, and on a timeout, dropped connection or 5xx looks for a new draft for that vendor and number
  (the mock's bill records carry no `source_email`; it is checked when present).
- Redirects are not followed and `trust_env=False` (the token never goes through an env proxy).
- The forbidden-path test is `tests/test_forbidden_paths.py`. The acceptance item "after a full sample
  run, actions.log contains only create_draft" needs T14/T15; `eval/score.py --erp-log` checks it.

### Rework after the phase 1 review (findings 1, 2, 15)
- `create_draft`: any 2xx with a readable integer `id` is a success. When the outcome is unknown
  (timeout, dropped connection, 3xx, 408, 5xx, or a 2xx without a readable id) the bills of that
  vendor and number are polled: an immediate read, then waits of 0.5, 1, 2, 4, 6, 8, 8 s (29.5 s in
  all). A new draft (not seen in the pre-read, `source_email` ours when the ERP returns it) is
  claimed; with several candidates the newest (highest id) is claimed, also when the pre-read
  failed. Other 4xx raise at once (the ERP refused; nothing was created). Still never sent twice.
- The recovery reads are single attempts (no GET retries inside the poll); with an ERP that hangs
  every read can take the 20 s timeout, so the worst case is longer than 30 s.

### Rework after the phase 1 review, round 2 (N5)
- A whole `create_draft` call (pre-read, POST, recovery) takes at most `CREATE_DRAFT_MAX_SECONDS`
  = 60 s wall clock, also exposed as `ErpClient.create_draft_max_seconds`. Elapsed time is the
  larger of the real clock (injectable `clock`) and the time charged for timeouts and waits.
- Reads inside `create_draft` (pre-read and recovery) use an 8 s timeout (`READ_TIMEOUT_IN_DRAFT`)
  and a timeout is never retried (the pre-read still retries fast 5xx / connection errors). The
  POST keeps 20 s (less if the budget is shorter). Recovery stops after 2 read timeouts in a row
  (`MAX_RECOVERY_TIMEOUTS`: the ERP hangs) or when the next wait plus a read would pass the budget.
  Worst case against a hanging ERP: 8 + 20 + 8 + 0.5 + 8 = 44.5 s (was about 272 s); an ERP that
  answers slowly is cut at 60 s. A fast-answering ERP still gets the full 29.5 s poll.
- The tester's virtual-time test counts every hanging request as 20 s whatever its timeout; it
  passes (80.5 s <= 90 s) because of the 2-timeouts stop. `tests/test_erp.py` checks the 60 s cap
  with a clock that honours the per-request timeouts.
- **Requirements for T15:** do not start a `create_draft` with less than
  `create_draft_max_seconds` left before the run deadline (write the fallback line instead, before
  any POST). Never write a fallback line for an email while its `create_draft` is in flight: wait
  for the call to return (it is bounded); a "review" line written while the draft lands is an
  automatic zero. The runner's deadline must therefore keep at least 60 s of margin for Phase B.
