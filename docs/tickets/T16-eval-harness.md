# T16 Evaluation harness and leak checks

Status: todo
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
