# Phase 1 tester review

## 1. Verdicts
- **T01: PASS, with conditions.** The code review is clean: multi-stage build, non-root uid 10001, no ports, no secrets, only `agent/` copied, `.dockerignore` correct. The variant image runs with exit 0 under read-only, cap-drop ALL and no network, and does not echo the token. I tried to build the real Dockerfile here: the pip stage passed, then apt failed (`Unable to locate package tesseract-ocr-fra`; deb.debian.org is blocked), which confirms the developer's claim. So "docker build succeeds" and "`tesseract --list-langs` shows fra/eng" are still unverified. `pip download` confirms Pillow 13.0.0 and all pins exist as cp312 manylinux wheels.
- **T02: FAIL.** Two of the bugs below (U+2028 line splitting, a huge amount making `Result` raise).
- **T03: FAIL.** CSS regex time cost, zero-width characters, multipart without a boundary.
- **T05: PASS, with minor defects.** The acceptance table (≥40 cases, half-up, per-line method) passes.
- **T11: FAIL.** Error handling in `create_draft` can lead to an automatic zero.
- **T16: FAIL.** The leak scanner, our safety net for the "personal data to a cloud model" zero, has real gaps.

## 2. Findings (most severe first; tests in tests/review/)

1. **major T11, agent/erp.py:262-273.** Any 2xx other than 200, or a 200 whose body is not JSON or has no `id`, raises `ErpError` without looking for the draft. The caller then writes `review` while the draft exists in the ERP: an automatic zero. Repro: POST stores the bill and answers 201 `{"id":5001}` → `ErpError("HTTP 201")`; expected 5001. The same happens with a 200 `<html>` body. The mock answers 200, so this is hypothetical there, but the cost is total. Tests: `test_create_draft_201_created_returns_id`, `test_create_draft_unreadable_success_answer_recovers_draft`.
2. **major T11, erp.py:276-299.** After a timeout, `_recover_draft` reads the bills only twice, immediately. A POST the ERP is still committing becomes visible later, the email ends `review`, and the late draft is a draft for a non-draft email. Repro: the draft becomes visible on the 3rd read → `ErpError`. Fix: poll for longer (for example up to 30 s) before declaring failure. Test: `test_create_draft_timeout_draft_visible_late_is_found`.
3. **major T16, eval/fake_relay.py:122-160 (`build_planted`).** Person names are planted only from the ERP seed and From/To/Reply-To display names. A name that appears only in a signature or a PDF (the likeliest leak in unseen emails and T17 cases) is never searched for. Repro: an email signed "Marguerite Delacroix", then a request containing it → no hit. Test: `test_names_in_bodies_and_pdfs_are_planted`.
4. **major T16, fake_relay.py:170-256 (`LeakScanner`).** Leaks it does not detect:
   - a zero-width character inside a lone surname;
   - a letter-spaced surname;
   - an IBAN split across JSON keys (the key text is joined between the values);
   - a URL-encoded or HTML-entity IBAN;
   - base64 not aligned at the start of the blob, and double base64;
   - a US phone in national form `(555) 606-6627` (the national form always adds a leading 0; the seed has US vendors with phones);
   - Cyrillic homoglyphs;
   - a partial IBAN.
   It does catch: a full name with zero-width characters, reversed order, lowercase without accents, list-split IBANs, url-safe base64 and UTF-16 base64. Test: `test_scanner_gap[*]` (10 cases).
5. **major T03, agent/ingest.py:413 (`_CSS_RULE_RE` `([^{}]{1,500})\{`).** The regex rescans up to 500 characters from every position. One 200 KB style block costs about 1.2 s; one 2 MB HTML part made of style tags costs about 12 s. A 40 MB email with many parts can burn minutes of the 25-minute deadline (the work is CPU-bound, and the GIL stops the 4 threads from sharing it). Test: `test_split_html_many_style_tags_fast` (11.6 s against a 2 s limit).
6. **major T03 (affects T10), ingest.py:371-375 and `_tidy`.** Zero-width characters (U+200B/C/D, U+2060, U+FEFF) and the soft hyphen survive in the subject, `text_body` and visible HTML. `app\u200broved` will defeat T10's keyword detectors, and `1\u200b234,50` breaks amount parsing. Test: `test_zero_width_chars_removed_from_visible_text`.
7. **major T02 (and T16), agent/models.py:213 (`ensure_ascii=False`) and eval/score.py:52 (`splitlines`).** U+2028, U+2029 and U+0085 in `invoice_number` or `po` (attacker-controlled text) are left raw. `str.splitlines()` then cuts the result line into invalid pieces and the result is lost. Fix: `ensure_ascii=True`, or strip these characters in `_clean_str`. Tests: `test_result_line_survives_splitlines[*]` (3), `test_score_reads_lines_with_u2028`.
8. **minor T02, models.py:202 → normalize.py:369.** `Result(total=Decimal("1E+30") or 1e30, or a 28-digit value).to_json_line()` raises `decimal.InvalidOperation`. That contradicts "Result never raises" and could lose a fallback line. Test: `test_result_huge_amount_never_raises[*]`.
9. **minor T03, ingest.py:162-192.** `Content-Type: multipart/mixed` with no boundary turns the whole body into attachment `part-1.bin` (type multipart/mixed). `text_body` is empty and `errors` is empty, so injection text there escapes. Test: `test_multipart_without_boundary_keeps_body_text`.
10. **minor T03, hidden-HTML gaps.** These stay in the visible text:
    - attribute or pseudo-class selectors;
    - `font-size:2px`;
    - `#eee`;
    - `color:black` with `background:#000000`;
    - `bgcolor` plus `<font color>`;
    - `var(--w)`;
    - `clip-path:inset(100%)`;
    - closed `<details>`.
    There is also a false positive: white text on a dark background goes to hidden. 27 other techniques are detected correctly. Test: `test_hidden_html_gap[*]` (8).
11. **minor T03, other ingest issues.**
    - The same error note is repeated (400 parts give 250 identical notes). Test: `test_errors_not_repeated`.
    - Uuencoded files inside a text/plain body are not extracted. Test: `test_uuencoded_attachment_in_plain_body_extracted`.
    - A 40 MB email peaks at about 234 MB of RAM, so 4 workers use about 1 GB before PDF work.
    - Nesting 3000+ levels deep falls back to raw text, which is acceptable.
12. **minor T05, normalize.py:38-42.** The `\bEUR\b` boundary means a currency code glued to the number returns None: "EUR1,212.50", "USD1,145.00", "1212.50EUR", "1 212,50EUR". None appear in the 20 samples. Test: `test_amount_currency_glued_to_number[*]`.
13. **minor T05, money.py:124-135.** When no rate is printed, any of 22 EU rates that reproduces the printed tax is accepted. A French invoice taxed at 19% passes as arithmetically correct. Test: `test_totals_ok_rate_inference_too_permissive`.
14. **minor T05, money.py:37-38 and normalize.py:56-59.**
    - Floats are accepted silently through `repr`, so `round2(0.1+0.2)` gives 0.30. That hides float contamination, against ARCHITECTURE 10. Test: `test_money_rejects_float_inputs`.
    - `compute_totals` can raise `InvalidOperation`, not the `ValueError` its docstring promises. `totals_ok` catches it. Test: `test_compute_totals_huge_raises_valueerror_only`.
    - `parse_date("2 mars 26")` returns None (a 2-digit year with a month name). Test: `test_two_digit_year_with_month_name`.
15. **minor T11, erp.py:296.** If the pre-read failed and two drafts match after a timeout, `_recover_draft` returns None, so the email goes to `review` although one draft is probably ours (the automatic-zero side). Claiming the newest is the safer error. Test: `test_create_draft_timeout_two_candidates_without_preread`.
16. **minor T16, score.py:102-105.** `is_attack` falls back to keyword matching per line, but eval/README says only "when no line carries that key". Test: `test_attack_key_overrides_keywords_globally`. score.py also does not check that a result's `bill_id` equals the id of the draft actually created.
17. **minor T02 and T14 notes.**
    - `to_dict` does not enforce the client enum, so an unknown folder (which T03 still processes) gives a schema-invalid line.
    - A `draft` with `bill_id=None` is kept as `draft`; T14 must downgrade it to `review`.
18. **minor T01.**
    - Transitive dependencies are not pinned (pdfminer.six, pypdfium2, httpcore, anyio, soupsieve…), so the build is not reproducible.
    - `.claude/` is not in `.dockerignore`. It is build context only and does not reach the image.

**Verified clean:**
- Security of the ERP calls:
  - Hostile clients send nothing. Tried: `nord/bills/1/post`, `../`, `%2F` (URL-encoded slash), U+2215, NUL, CR/LF, fullwidth letters, `//evil`, `@evil`.
  - Hostile vendor ids send nothing: `1/bank`, negatives, bool, float, string.
  - Hostile numbers and refs stay in the query string or body.
  - Redirects are not followed and no env proxy is used. `create_draft` is never sent twice. Only erp.py references `create_draft`. No forbidden strings appear in agent/.
  - Against the mock ERP, all hostile calls together logged only `create_draft` actions.
- Logs carry no vendor contact data, IBAN or token.
- No secrets in the repo or the image.
- No regex hangs on 50,000-character adversarial strings (ReDoS), apart from the CSS rule regex in finding 5.
- Random and garbled MIME never raised.
- Half-up rounding and per-line totals are exact.

## 3. Deviation judgements
- Pillow 13.0.0: acceptable (the wheel exists for cp312 manylinux).
- `check_iban` retried like GETs: acceptable (read-only).
- List calls raise `ErpError` instead of returning `[]`: acceptable, and correct.
- `create_draft` never retried, pre-read, claims a new matching draft after an error: acceptable in design. It cannot create a second draft, and when the pre-read worked it does not claim a draft that already existed (tested). The bias toward claiming is right: a wrong claim costs ERP points, a missed claim is a zero. Defective in findings 1, 2 and 15.
- `Email.errors`, `ExtractedDoc.tax_rate`, `Result.to_dict()`, `date_is_ambiguous()`, `compute_totals(default_rate=)`: acceptable.
- "Result never raises", bad decision becomes review: acceptable in intent, defective in finding 8.
- Price parsing without a hint ("4.785" → 4.785, "17,835" → 17835): a defect for French vendors. In French a comma is always the decimal separator, so 17,835 means 17.835 €. Acceptable only if T06 and T09 always pass the document's hint. Better: detect the format per document, or return None for a comma followed by 3 digits with no hint.
- score.py identifying attacks by the "attack" key or keywords: acceptable for the samples, but the per-line fallback contradicts its own README (finding 16).

## 4. Test runs (Python 3.13)
- **Existing suite** (`--ignore=tests/review`): 391 passed in 8 s.
- **Python 3.12:** not re-run. python3.12 has no pytest installed here, so the developer's 3.12 claim is unverified.
- **tests/review:** 277 tests, 233 passed, 44 failed. Every failure is an intentional bug or gap demonstration, by file: t02 6, t03 13, t05 8, t11 4, t16 13.
- **Full `pytest`:** 624 passed, 44 failed in 25 s. The review tests are collected by default, so the developer's default run now shows these failures until they are fixed.

Files are in /home/user/chef-pixel/tests/review/: `_util.py`, `test_review_t01_docker.py`, `test_review_t02_models.py`, `test_review_t03_ingest.py`, `test_review_t05_normalize.py`, `test_review_t11_erp.py`, `test_review_t16_eval.py`. Nothing under agent/, eval/ or the Dockerfile was edited, and nothing was committed. Memory was not used.