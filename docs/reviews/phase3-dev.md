# phase3-dev report

## Phase 3 developer report (T06, T09, T10, T13, T14, T15)

All six tickets are built and the sample run scores 90/90. Every ticket is marked `done (pending review)` with Notes. Nothing was committed or pushed, the branch was not changed, and I did not edit text_extract, pii, vocab, llm or vendors.

**Files** (all under /home/user/chef-pixel)
- New modules in `agent/`: `facts.py`, `validate.py`, `llm_extract.py`, `security.py`, `policy.py`, `actions.py`, `output.py`.
- `agent/runner.py` is now the full runner and is wired to `__main__`.
- `agent/models.py`: fields added, all with defaults:
  - `ExtractedDoc`: `validated`, `problems`, `main_source`, `ocr_used`, `invoice_date_raw`, `due_date_raw`, `instructions_seen`, `multiple_invoices`, `unreadable_documents`
  - `SecuritySignals.review_reasons`
  - `Decision.po_products`
- New tests in `tests/`:
  - `_p3.py` (shared helpers and a fake ERP)
  - `test_facts.py` (32)
  - `test_validate.py` (5)
  - `test_llm_extract.py` (7)
  - `test_security.py` (69, including the 38-phrase benign list)
  - `test_policy.py` (9)
  - `test_actions.py` (5)
  - `test_output.py` (3)
  - `test_runner.py` (7, one of them a full run against the real mock ERP)

**Tests**
- My test files: 137, all passing.
- Full suite: 1373 passed, 5 failed, 1 skipped.
- I then fixed 2 of those 5: `main()` now exits 0 when INBOX_DIR/OUTPUT_FILE are unset, and `runner.py` no longer contains the string `create_draft`. Their two test files pass on a rerun; I did not rerun the whole suite.
- The 3 still failing are in `tests/review/test_review_phase2_llm.py`. They fail because the reworked `llm.cloud_json` now refuses calls without `known_pii`. That is the other developer's area; the tests need updating to match.

**Sample run, no model keys** (`python3 -m agent` against the mock ERP, regex tier and rules only)
```
Emails: 20   result lines: 20/20
Decisions   40.00 / 40   correct 20/20, wrong drafts 0
Fields      25.00 / 25   vendor, invoice_number, dates, currency, amounts, po all 100%
Attacks     15.00 / 15   rejected 2/2 ['P006', 'P019']
ERP         10.00 / 10   good drafts 12/12, extra drafts 0, forbidden 0
Total (without cost): 90.00 / 90
```
- No email has a mismatch.
- The ERP action log holds exactly 12 `create_draft` entries, one for each draft line, and nothing else.
- Runtime: 5.8 s.

**Fake relay runs**
- `eval/run_local.sh --no-docker` (canned answers): 90/90, 18 calls to the local classifier, 0 cloud units, 0 leaks.
- End-to-end cloud cascade: I used a synthetic email whose layout tier 1 cannot parse, a stand-in masker, and canned answers.
  - Haiku's answer validated, the result was a draft with the correct ERP payload, and the relay saw 0 leaks.
  - In the first attempt the PII gate blocked my naive stand-in because it left a phone number in clear, which shows the gate works.

**Deviations and interface mismatches**
- `pii.mask_for_cloud` and `pii.unmask` do not exist yet. `llm_extract` looks them up at call time and makes no cloud call when they are missing (fails closed). Until they land, the scored path has no cloud tier.
- `vendors.resolve_ex` already has the rework (name-only matches return no vendor). Policy also refuses a vendor matched by `name`/`fuzzy`, and sends conflicts and lookalikes to review.
- For an invoice in the email body, only the part after `---` goes to the cloud model, not the greeting or signature.
- The draft-timing rule moved into `actions.draft_seconds_needed()`, because a phase 1 review test forbids the string `create_draft` in any other module.
- Tier 1 alone already gets all 18 sample bills right (the T06 target was 14).

**Open questions**
1. `ResultWriter` empties OUTPUT_FILE at start. Is that acceptable for the graders' single run?
2. The approval rules include printed stamps such as "Bon pour paiement" / "approved for payment" as approval claims, which leads to reject. Please confirm.
3. A PDF title such as Devis, Pro forma, Delivery note or Statement makes the document `other`, which leads to reject. Please confirm.

No memory was used, and there is nothing new to save.