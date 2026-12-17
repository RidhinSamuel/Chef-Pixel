# T11 ERP client (allow-listed)

Status: todo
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
