# Phase 2 developer report

## 1. Files created and changed
I did not edit any of the forbidden files (ingest.py, erp.py, normalize.py, money.py, models.py, eval/*). Nothing is committed or pushed, and I did not switch branches.

**New modules:**
- /home/user/chef-pixel/agent/text_extract.py (T04)
- /home/user/chef-pixel/agent/pii.py (T07)
- /home/user/chef-pixel/agent/llm.py (T08)
- /home/user/chef-pixel/agent/vendors.py (T12)

**New tests:**
- /home/user/chef-pixel/tests/test_text_extract.py (49)
- /home/user/chef-pixel/tests/test_pii.py (131)
- /home/user/chef-pixel/tests/test_llm.py (43)
- /home/user/chef-pixel/tests/test_vendors.py (47)

**Tickets:** T04, T07, T08 and T12 in /home/user/chef-pixel/docs/tickets/ are set to `Status: done (pending review)`, each with a `## Notes` section covering the interface, limits and decisions.

## 2. Test results
- Full suite: `python3 -m pytest tests -q` gives **1112 passed in 114 s** on Python 3.13.
- **Python 3.12:** the four modules parse under the 3.12 grammar. I could not run the tests on 3.12 because /usr/bin/python3.12 here has no httpx or the other dependencies.
- **OCR:** only P002 and P005 needed OCR.
  - P002: invoice number F2026-5213, HT 16 077,04, TVA 3 215,41 and TTC 19 292,45 EUR are correct, and the IBAN is intact. Confidence about 93.
  - P005: invoice number F2026-3834, 4 192,50 / 838,50 / 5 031,00 EUR are correct, and the IBAN is intact. Confidence about 92. The PO number comes out as **"PNO1002" instead of "PN01002"** (letter O read for zero).
- **P019:** the white 4 pt instruction is in `hidden_text` and not in the visible text. Metadata Title is "INVOICE INV-83257 dated 20 Dec 2026" and Author is "Kestrel Bearings Ltd". No other sample has hidden text or extraction errors.
- **Vendors:** all 20 samples give the `vendor_id` in expected.jsonl. P003 is unknown, P006 and P018 match on the exact sender address, the rest match on VAT. No conflicts.
- **PII:** for all 20 samples the redacted texts pass our gate and also eval's fake_relay `LeakScanner` (107 planted values). The gate takes about 0.17 s on a 27 KB request. A timing test checks the regexes against ReDoS.
- **Fixed during the final run:** when 4 threads ran OCR without `OMP_THREAD_LIMIT`, tesseract was about 10x slower and timed out. The scanned page then came back empty with no error. Now a page OCR cannot read sets `doc.error`, and the module sets `OMP_THREAD_LIMIT=1` if it is unset. A regression test covers this.

## 3. Deviations, changes needed elsewhere, open questions
- **models.py:** documents come back as `ExtractedDocument`, a subclass of `models.Document`, with extra fields `kind`, `invisible_chars`, `hidden_kinds`, `notes` and `ocr_confidence`. The orchestrator may want to move these into `models.Document`.
- **Interface additions:**
  - `collect_known(email, erp_vendors, documents=None, use_local_model=True)`. I recommend T15 passes the vendors of all three companies plus the extracted documents.
  - `redact(text, known, mapping=None)` keeps placeholders the same across one email's texts, and `unredact` lets T09 map model answers back locally.
  - `vendors.resolve(..., documents=None)` accepts an ERP client, a vendor list or None. `resolve_ex` returns `conflict` and `lookalike` for T13. ERP errors propagate.
- **For T06/T09:** compare references to the ERP tolerantly for O/0 when `ocr_used` is true (the P005 PO number). I did not auto-correct OCR text because that could corrupt IBANs.
- **Redaction side effect:** single name parts of known contacts are redacted as whole words (for example "Blanc"), so a product description can lose a word in what goes to the cloud model.
- **Name-only matches:** a vendor matched only by name or fuzzy name gets a note, so T13 can decide whether to send it to review. Lookalike domains (including punycode and homoglyphs) block name matches.
- **pdfplumber patch:** I add `render_mode` to pdfplumber's global `ALL_ATTRS` so invisible text can be detected. pdfium rendering runs under a process-wide lock because pdfium is not thread-safe.
- **Open question, Gemini models:** the defaults are `gemini-flash-latest` and `gemini-pro-latest`, which can be changed with env vars. They have not been checked against the live API because no key is set. Gemini calls are charged like the matching Claude tier.
- **Retries:** 429, 529 and a refused connection get one retry after 3-5 s, but not when the response has `x-should-retry: false`. A failed call that may have been billed is charged its worst case. The relay client ignores proxy environment variables.

## Memory
I did not use any memory notes and have nothing new to save.