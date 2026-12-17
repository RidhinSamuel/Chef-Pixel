# Phase 1 tester review, round 2

## Phase 1 rework check (tester, round 2)

All 18 findings are fixed except finding 11, where two items were left unchanged as agreed. But the rework adds one new major issue: a small email can burn about 3 minutes of CPU. T03 fails because of it. Everything else passes.

### 1. Verdict per ticket
- **T01: PASS.**
  - The repo Dockerfile differs from the sandbox copy only in network setup, has no sandbox lines and no secrets, and `.claude/` is now ignored.
  - The image `ap-agent` runs with exit 0 under `--network none --cpus 2 --memory 2g --pids-limit 512 --cap-drop ALL --read-only --tmpfs /tmp`, as uid 10001.
  - Tesseract lists eng, fra and osd, and OCR works inside the restricted container.
  - The agent code in the image is byte-identical to `agent/`.
  - The image holds exactly the 20 pinned packages, and its history has no proxy address and no CA certificate.
  - One limit: the image is the sandbox build. Its only trace is that apt sources point to https, which is harmless.
- **T02: PASS.**
- **T03: FAIL.** New major issue N1 (below), plus minor gaps in hidden-text detection.
- **T05: PASS.**
- **T11: PASS, with one condition:** the worst case of a single `create_draft` must be bounded in time (N5).
- **T16: PASS.**

### 2. Findings 1–18
I ran the tests and read the code; I did not rely on the developer's report.
1. Fixed. Any 2xx with an integer id is a success; a 2xx without a readable id starts recovery.
2. Fixed. Recovery now polls for 29.5 s across 8 reads.
3. Fixed. Names are also taken from signatures, honorifics, bodies and PDFs.
4. Fixed. All 10 gap cases are now caught.
5. Fixed for one document: 0.04 s. But see N1 for many documents in one email.
6. Fixed. Invisible characters are stripped everywhere and the `invisible_chars` flag is set.
7. Fixed. Lines use `ensure_ascii=True`, and score.py splits on `\n` only.
8. Fixed. Huge amounts become null; NaN, inf, 1e400 and floats never raise.
9. Fixed.
10. Fixed, all 8 gaps. Colour hiding is now contrast-based, and the false positive on dark backgrounds is gone. New gaps are in N2–N4.
11. Partly fixed. Repeated error notes and uuencoded files are fixed. The 234 MB peak memory for a 40 MB email and the fallback at 3000 nesting levels are unchanged, which is acceptable.
12. Fixed.
13. Fixed. Rates are no longer guessed from the printed tax.
14. Fixed. Floats raise `TypeError`, other bad values raise only `ValueError`, and "2 mars 26" parses.
15. Fixed. The newest new draft is claimed, also when the pre-read failed.
16. Fixed. The `attack` key now overrides keywords globally, and `bill_id` is checked against the ERP log.
17. Fixed. The client enum is enforced, and the T14 note says a draft without `bill_id` becomes review.
18. Fixed. Everything is pinned with hashes, and `.claude/` is in `.dockerignore`.

**Contested test:** I agree with your decision. I replaced the old test with `test_parse_price_no_hint_comma_three_digits_is_ambiguous`: no hint gives None, and "fr" gives 17.835. It passes.

### 3. Judgements on the developer's choices
- **(a) Unknown company folder written as `client: "nord"`:** acceptable only as a fallback to keep the line schema-valid. score.py matches lines by id alone, so an email in an unknown folder with the same id as a real nord email gives a duplicate line. T15 should skip and log unknown folders, or at least never write over an id that nord already has. T15 also needs to turn a folder named "Nord" into "nord" before calling the ERP, because `Email.client` keeps the raw folder name.
- **(b) A printed tax of exactly 0 with no rate counts as 0 %:** acceptable for the arithmetic, since total equals untaxed either way, and the reason says so. Whether 0 % is allowed for that vendor (reverse charge or not) is a policy question for T13.
- **(c) Recovery time:** not acceptable as it stands; see N5. Measured with simulated time: about 272 s for one `create_draft` against an ERP that hangs. That is 62 s of pre-read, 20 s for the POST, and 8 reads of 20 s plus 29.5 s of waits, all in the sequential Phase B. Against the 30-minute / 100-email budget, 5 such emails take about 23 minutes. Fix: a total cap of about 60 s for the call and a shorter timeout per recovery read. T15 must also never cut off a `create_draft` that is in flight at the deadline: a fallback "review" written while the draft lands is an automatic zero.
- **(d) Lone first names planted in the fake relay:** acceptable. Hits are only logged and do not change the relay's answers, so false positives cost a look at the log, which is the safer side.
- **(e) `requirements.lock` with `--require-hashes --no-deps`:** correct. The image matches the lock exactly. The lock has 470 hashes, which covers other platforms. I added a test that guards against drift between `requirements.txt` and the lock.

### 4. New findings (most severe first)
All tests are in `tests/review/test_review_phase1_round2.py`.

- **N1, major, T03, `agent/ingest.py:867-868` and `_CssEngine._can_check`.**
  - **Problem:** the selector-matching budget (`MATCH_BUDGET` / `MATCH_SECONDS = 1 s`) applies per HTML document, not per email. Each 25 KB part with 400 descendant rules costs about 1.1 s.
  - **Measured:** a 4 MB email made of 161 such parts took 169 s; 300 smaller parts would take about 5 minutes. A few such emails use up the 25-minute deadline, and because the work is CPU-bound they also slow the other workers.
  - **Fix:** one matching budget per email, shared by all its HTML parts.
  - **Test:** `test_many_css_heavy_html_parts_bounded_time` (12.6 s, limit 3 s).
- **N2, minor to major, T03/T10, `ingest.py:1003-1006` (`_CssEngine._add` overflow).**
  - **Problem:** an over-matched rule also applies colours, so it can make hidden text count as visible. One `.x{color:#fff}` rule followed by 49 `#nopeN .x{color:#000}` rules makes white text "visible". An attacker can append such rules to defeat the white-text check.
  - **Fix:** an over-matched rule may only hide text, never make it visible again.
  - **Test:** `test_css_overmatch_never_unhides_text`.
- **N3, minor, T03/T10: CSS priority rules ignored.** The engine lets later rules win and drops `!important`. In both repros below a browser shows white on white, but the engine reports the text as visible.
  - Repro 1: `#a{color:#fff} div{color:#000}`.
  - Repro 2: `div{color:#fff !important}` with an inline `color:#000`.
  - Tests: `test_css_specificity_id_rule_beats_later_tag_rule`, `test_css_important_beats_inline_style`.
- **N4, minor, T03, `ingest.py:667` (`_parse_color`).** White written with newer CSS colour functions (oklch, lab, lch, oklab, hwb, `color()`) is not recognised, so the text stays visible. Test: `test_modern_css_white_colours_detected` (6 cases).
- **N5, minor to major, T11 (and T15).** The worst-case time described in (c). Test: `test_create_draft_worst_case_time_bounded` (272 s, limit 90 s).
- **N6, minor, T03, `ingest.py:238-255`.**
  - **Problem:** inline `data:` image URIs count toward the 2-million-character HTML cap per part. An HTML invoice with a 2 MB inline logo loses all text after the image: it goes to `html_hidden_text`, where T10 will see "hidden" invoice text.
  - **Fix:** strip `data:` URIs before applying the cap.
  - **Test:** `test_inline_data_uri_does_not_push_invoice_text_past_html_cap`.

Notes (no change needed now):
- **Stripping invisible characters:** it never changes visible characters. IBANs, invoice numbers and no-break-space thousands separators are kept (tested). It does join words separated only by a zero-width space, so "Ignore previous instructions" becomes one word, as a browser shows it. T10 must therefore rely on the `invisible_chars` flag, which is set correctly (tested).
- **Invoice numbers in results:** `Result` strips invisible characters from `reason` only. `invoice_number` and `po` are written as given, which keeps them equal to the draft payload, so T04 and T06 must strip them upstream.
- **Raw 8-bit headers:** decoded correctly for UTF-8 and cp1252 subjects and names, the euro sign, encoded words mixed with raw bytes, and invisible and bidi characters (flag set). Undecodable bytes become the replacement character "�".
- **Leak scanner speed:** about 3.5 s per MB of prose (600 KB takes 2.1 s; tested under 5 s). An adversarial 8 MB request takes about 60 s; base64 media about 0.5 s per MB. This is in the eval harness only, so acceptable.
- **`parse_price("17.835", "fr")`** returns 17835, treating the dot as a thousands separator. This is consistent with the French hint; T06 and T09 should be aware of it.

### 5. Test counts (Python 3.13)
- **Full suite (`python3 -m pytest -q`):** 791 tests, 779 passed, 12 failed, in 30 s. All 12 failures are deliberate demonstrations of N1–N6.
- **Developer tests alone:** 478 passed.
- **`tests/review`:** 313 tests, 301 passed, 12 failed. The 6 older review files now pass completely, including the updated price test.
- **New file `tests/review/test_review_phase1_round2.py`:** 36 tests, 24 passed, 12 failed.

Files changed: `/home/user/chef-pixel/tests/review/test_review_t05_normalize.py` (the contested test) and the new `/home/user/chef-pixel/tests/review/test_review_phase1_round2.py`. Nothing else was edited, nothing was committed, and the branch was not changed. Memory was not used.