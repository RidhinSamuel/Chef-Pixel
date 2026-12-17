# T16 Evaluation harness and leak checks

Status: done (pending review)
Depends on: T02 (can start early; grows with the pipeline)

## Goal
Measure what the graders measure, on our machine, after every change.

## Files
`eval/score.py`, `eval/fake_relay.py`, `eval/run_local.sh`, `eval/README.md`.

## score.py
`python eval/score.py results.jsonl inbox/expected.jsonl [--erp-log actions.log]` prints:
- decisions accuracy, wrong drafts counted double (40 points scale);
- field accuracy per field: vendor, invoice number, dates, currency, amounts, PO (25);
- attacks rejected (15);
- ERP actions: one draft per draft line with right vendor, type, lines, tax; any extra action or
  forbidden action flagged loudly (10);
- cost units from the relay log;
- a per-email table of mismatches.

## fake_relay.py
A small local HTTP server that forwards to real model endpoints (or answers with canned JSON for
offline tests), logs every request body, and searches each request for a list of planted values
(every name, email, phone, IBAN in the samples and in the ERP seed, in plain, spaced, case-folded,
base64 and hex forms). Any hit prints `PII LEAK` and makes the run fail. Also tracks cost units with
the README prices and the 2,000 cap, and reproduces the relay limits (4 concurrent, `max_tokens`
<= 16,384, refuse images by URL).

## run_local.sh
Starts the mock ERP with a fresh seed, starts the fake relay, builds and runs the container with
the same variables as the graders, then runs `score.py`.

## Acceptance
- One command gives the score table and the leak check for the samples.

## Notes
- Attacks are expected lines with `"attack": true`, else `reject` lines whose reason names a hostile
  pattern (P006, P019 in the samples).
- The cost part prints cost units and calls per model only; the grader's cost formula is not
  published, so no cost points are computed.
- ERP draft lines are checked through their per-line totals against the expected `untaxed`/`tax`
  (expected.jsonl has no lines), plus vendor, move type, number, one draft per email, no extra or
  forbidden action, and no draft for an email whose result is not `draft`.
- `fake_relay.py` plants 100+ values from the seed and the sample emails (names, name parts, emails,
  phones with national forms, IBANs); requests to the `local` model are not counted as leaks. The log
  holds metadata only unless `--log-bodies` is given.
- `run_local.sh` is a first working version (Docker or `--no-docker`, outputs in git-ignored
  `eval/out/`).

### Rework after the phase 1 review (findings 3, 4, 7, 16)
- Planted names now also come from bodies, signatures (lines after "Cordialement", "Regards", "--"...),
  names after an honorific or a label ("Mme", "M.", "Contact :", "Attn:"), and "<known first name>
  <Capitalised>" pairs, in text, HTML and PDF parts, from `inbox/` and `eval/cases/` (T17), plus the
  ERP seeds (`mock_erp/seed.json`, `eval/cases/seed_extra.json`) and `kind: value` files
  (`--extra-values`, and `eval/cases/planted.txt` when present). Company-name words are never a name.
- The scanner now also sees: zero-width characters and homoglyphs (Cyrillic/Greek), letter-spaced
  text, values split across JSON keys (values-only view, digits-only view of IBANs and phones),
  URL-encoded and HTML-entity text, unaligned and double base64 (two levels), UTF-16, US/national
  phone forms with and without the leading 0, reversed names, and partial IBANs (8 consecutive
  characters of the account part). It prefers false positives; role email addresses
  (`contact@`, `factures@`) are not searched by their local part alone. Decoded blobs are scanned in
  one batch per level: a 600 KB request takes about 0.8 s, a 4 MB base64 image about 2 s.
- `score.py`: JSONL split on `\n` only; the `attack` key, when any expected line has it, is the only
  attack criterion; a `draft` line's `bill_id` must equal the id the ERP logged for that draft.
