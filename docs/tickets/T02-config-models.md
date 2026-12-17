# T02 Config and shared data models

Status: done (pending review)
Depends on: T01

## Goal
One place for settings and the dataclasses every module exchanges, so tickets can be built in
parallel against stable interfaces.

## Files
`agent/config.py`, `agent/models.py`, `tests/test_models.py`.

## config.py
Read once from the environment: `INBOX_DIR`, `OUTPUT_FILE`, `ERP_URL`, `ERP_TOKEN`,
`ANTHROPIC_BASE_URL`, `ANTHROPIC_API_KEY`, `OPENAI_BASE_URL`, `OPENAI_API_KEY`. Plus tunables with
defaults: `DEADLINE_SECONDS=1500`, `WORKERS=4`, `BUDGET_SONNET_OFF=1500`, `BUDGET_CLOUD_OFF=1850`,
`HAIKU_MODEL="claude-haiku-5-5"`, `SONNET_MODEL="claude-sonnet-5-5"`, `LOCAL_MODEL="local"`.
Development only: `GEMINI_API_KEY`, `GEMINI_FAST_MODEL`, `GEMINI_STRONG_MODEL` (see T08).
Missing model variables must not crash: the matching tiers are just disabled.

## models.py (dataclasses)
- `Attachment(filename: str, content_type: str, data: bytes)`
- `Email(id, client, path, subject, from_name, from_addr, reply_to, to, date, text_body,
  html_visible_text, html_hidden_text, attachments: list[Attachment], headers: dict)`
- `Document(source: str, visible_text: str, hidden_text: str, metadata: dict[str, str],
  pages: int, ocr_used: bool, error: str | None)` where `source` is `"body"`, `"pdf:<name>"` or
  `"image:<name>"`.
- `Line(description: str, qty: Decimal, unit_price: Decimal, tax_rate: Decimal | None,
  line_total: Decimal | None)`
- `ExtractedDoc(doc_type, vendor_name, vendor_vat, vendor_email_domain, invoice_number,
  invoice_date, due_date, currency, po, lines: list[Line], untaxed, tax, total, ibans: list[str],
  tier: str, confidence: float, notes: list[str])`. Dates are ISO strings, amounts `Decimal`.
- `SecuritySignals(suspicious: bool, bank_change: bool, reasons: list[str])`
- `Decision(decision: Literal["draft","review","reject"], reason: str, move_type: str | None)`
- `Result` mirroring `schema/result.schema.json`, with `to_json_line()` that formats amounts as
  2-decimal strings and dates as `YYYY-MM-DD`.

## Acceptance
- `Result.to_json_line()` output validates against `schema/result.schema.json` (test with
  `jsonschema`, dev dependency) for a draft, a review and a reject example.

## Notes
- Added fields (with defaults): `Email.errors`, `ExtractedDoc.tax_rate` (single printed rate used by
  `money.totals_ok`). Every field of `Email`, `Document`, `ExtractedDoc`, `SecuritySignals` after the
  first ones has a default.
- `Result.to_dict()` added. `to_json_line()` never raises: an unknown decision becomes `review`, an
  unknown doc type `other`, bad values become `null`, `bill_id` is dropped unless the decision is
  `draft`, confidence is clamped, the reason is one line of at most 400 characters.
- `config`: `load_settings(env)`, `get_settings()` (read once), `reset_settings()` for tests,
  `Settings.redacted()`, and `*_enabled` / `cloud_provider` properties. Malformed tunables fall back to
  their defaults; secrets are kept out of `repr`.

### Rework after the phase 1 review (findings 7, 8, 17)
- `to_json_line()` writes with `ensure_ascii=True`: U+2028, U+2029, U+0085 and every other non-ASCII
  character are `\uXXXX` escapes, so a line can never be split by `str.splitlines()`. The reason also
  has line separators and invisible characters removed; other strings are capped at 200 characters.
- Absurd amounts (10^15 and above, or beyond Decimal precision) become `null` instead of raising.
- `Email.invisible_chars` added (T03 sets it; a hidden-content signal for T10).
- Client enum: `canonical_client()` maps `Nord`/` NORD ` to `nord`. A folder that is not one of the
  three companies is still processed (T03), but the line must stay schema-valid: `to_dict()` writes
  `client: "nord"` (FALLBACK_CLIENT) and starts the reason with "Unknown company folder, ...".
  Such an email can only be `review`/`reject` in practice (the ERP has no such company).
- For T14: `Result` keeps a `draft` with `bill_id=None` as `draft`; T14 must not write that (a draft
  decision needs the id returned by `erp.create_draft`; if creation failed the decision is `review`).
