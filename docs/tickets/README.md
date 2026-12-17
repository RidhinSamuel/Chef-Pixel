# Tickets

Read `docs/ARCHITECTURE.md` before any ticket. Each ticket lists what it depends on; build in the
order of the waves below. Tickets in the same wave can be built in parallel by different agents.

| Wave | Tickets |
|---|---|
| 1 | T01 skeleton and Docker, T02 config and models |
| 2 | T03 ingest, T05 normalize and money, T11 ERP client, T16 eval harness |
| 3 | T04 text extraction, T07 PII, T08 LLM layer, T12 vendors |
| 4 | T06 regex facts, T09 LLM extraction and validation, T10 security |
| 5 | T13 policy, T14 actions and output |
| 6 | T15 runner |
| 7 | T17 adversarial cases, then tuning on the samples |
| 8 | T18 NOTES.md and AI_USAGE.md |

## Rules for every ticket

- Python 3.12, standard library first. Use `Decimal` for money.
- Unit tests in `tests/` with `pytest`; tests must not call real models or a real ERP.
- Never add code that calls an ERP endpoint not listed in ARCHITECTURE section 6.
- Never send anything to a cloud model except through `agent/llm.py`, which applies the PII gate.
- Nothing written only for the 20 samples: they are examples of unseen data, not the test.
- Mark a ticket done by changing its `Status:` line and noting anything left out.
