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
