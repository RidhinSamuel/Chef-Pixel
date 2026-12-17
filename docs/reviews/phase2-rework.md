# phase2-rework report

## Phase 2 rework: done, not committed

All the findings are fixed except one review test I contest (m5, below). Nothing is committed or pushed, and the branch is unchanged. I did not rebuild the Docker image (you asked me to skip it), so the child-process change has only been checked in this sandbox.

**Findings**
- **B1, fixed.** PDFs and images are now read in a separate child process with a 700 MB memory limit and a 60 s time limit per document; the `deadline` argument shortens it.
  - The child runs through `python -c`, so the main program is never re-run inside it.
  - If the child runs out of memory, crashes or times out, the document gets `error` set. Nothing raises and nothing hangs.
  - At most 2 children run at once (env `DOC_WORKERS`) and they are reused. One that grew large or failed is replaced.
  - Before any parsing, a byte cap now also counts Form XObjects, recursively and once per time each is drawn, so repeated drawing counts too. Self-drawing forms are refused. The caps are 16 MB per page and 48 MB per document.
  - The tester's bombs are now refused in under 1 s. With the caps switched off, the child hits its memory limit after about 20 s, or the time limit, and the main process stays at 83 MB.
- **7b, done.** `pii.mask_for_cloud(text, known, mapping=None)`, `pii.unmask(value, mapping)` and `agent/vocab.py` (about 700 allowed words, common first names removed) work as the architecture describes. Masking fails closed: an error returns an empty string. `cloud_json` now refuses to send when `known_pii` is None.
  - Checked on all 20 samples, both with the known values and with nothing known: `LeakScanner` finds nothing, every number survives, and the totals labels are still there.
- **M1, fixed.** Without the local model, names are now collected from forwarded or quoted header lines (`De :`, `From:`, `À :`, `Cc:`, `Envoyé par`…), including `From:` lines with no address, from greetings (`Dear X,`), from the 1–3 lines just before a phone or email line, and from capitalised words in attachment file names.
- **M2, fixed.** The local name finder now reads the whole text in overlapping chunks, up to 200,000 characters, without the duplicated body and with name-bearing headers only.
- **m1, m2, fixed.** Particles such as `Le` or `van` stay inside the name. `x at y dot z` addresses are caught and redacted. A bare BIC with no digits is still not redacted.
- **m3, fixed.**
  - "first name + capital word" pairs are skipped on lines with amounts, when another capital word or a digit follows, or when the second word is an invoice word.
  - Names found only that way are redacted as a whole, never word by word, in both the redactor and the gate.
  - A number after a business label on its line, or in a cell under one on the line above, is not taken for a phone or an account.
  - Groups of 4-digit numbers need four groups before they count as an account number.
- **m4, fixed.** These now count as hidden: text covered by a later opaque box or image, fill alpha 0, clipped out, and text over an image whose area looks uniform in a quick render (best effort). Invisible text is visible only over an image covering at least half the page, the OCR layer of a scan.
- **m5, fixed but test contested.** An unreadable 200 answer is now charged its worst case. The tester's 3 cases still fail only because they call `cloud_json` without `known_pii`, which 7b now refuses before sending anything. With `known_pii=set()` they pass; my equivalent test is in `tests/test_llm.py`. The reason is in the T08 Notes.
- **m6, fixed.** `gemini_schema` now produces only schemas Gemini accepts. A map field is sent as JSON text and turned back into an object in the answer (`gemini_restore`). `thinkingConfig` is set: 0 for Flash, 512 for Pro, added on top of the output limit and the budget.
- **m7 and 7d, fixed.**
  - An EIN printed in its usual forms now matches (it needs a tax label before it).
  - A name-only or fuzzy match now gives no vendor ("unknown"); the candidate goes in `Resolution.candidate`/`candidate_how` and the notes.
  - A VAT match from a free-mail address, or under another company's name, is now a conflict.
  - All 20 samples still resolve as expected.

**Masked text, sample P001 (main document)**
```
[W1] [W2]
[W3] - VAT/ID FR64789012341
FACTURE  No. F2026-1579
Date : 14/11/2026 Echeance : 14/12/2026
Client : [W4] du [W5] SARL, [W6] - TVA FR37902345677
Votre commande : PS01001
Designation | Qte | PU HT | Total HT
[W7] malt 25kg | 7 | 31.275 | 218,93 EUR
Bottle 33cl (pallet) | 15 | 412.0 | 6 180,00 EUR
Total HT: 6 398,93 EUR
TVA 10%: 639,89 EUR
Total TTC: 7 038,82 EUR
IBAN : [IBAN_1]
```

**Timings** (this sandbox, 4 CPUs)

| What | Time |
|---|---|
| Starting a child process (once per child) | about 0.4 s |
| Extra time per text PDF in the child (15 sample PDFs) | about 20 ms (30 ms vs 11 ms in process) |
| OCR P002 / P005, in the child | 5.0 s / 4.5 s (same as in process) |

**Tests** (`python3 -m pytest -q`, run once at the end, before two docstring-only edits): 1373 passed, 1 skipped, 5 failed.
- 3 failures are the contested m5 cases.
- 2 failures come from phase 3 work by the other developer, in `agent/runner.py`:
  - `test_review_t01_docker::test_main_exits_zero_without_env`: the runner now exits with code 2 when `INBOX_DIR` and `OUTPUT_FILE` are not set.
  - `test_review_t11_erp::test_only_actions_and_erp_may_call_create_draft`: `runner.py` calls `create_draft`.

All other `tests/review` tests pass, including the 18 remaining phase 2 demonstration tests.

**Other notes**
- `agent/llm_extract.py` (phase 3) already uses `mask_for_cloud`/`unmask` with these signatures.
- I did not touch `agent/models.py`. Its changes are the other developer's, and the extraction fields were not moved into `Document`.
- Tests that monkeypatch internal functions of `text_extract` must set `ISOLATE = False`. Limit constants are passed to the child automatically.
- Policy (T13) should send `Resolution.conflict` to review, and treat a `candidate` vendor as unknown.

**Files**
- New: `agent/vocab.py`.
- Changed: `agent/text_extract.py`, `agent/pii.py`, `agent/llm.py`, `agent/vendors.py`, `tests/test_text_extract.py`, `tests/test_pii.py`, `tests/test_llm.py`, `tests/test_vendors.py`.
- Notes added to T04, T07, T08 and T12, each now marked "reworked after the phase 2 review (pending review)".

I did not use memory and have nothing to save.