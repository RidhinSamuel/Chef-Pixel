# Phase 2 tester review

## Phase 2 tester review

### 1. Verdicts
- **T04 text extraction: FAIL.** A PDF of about 100 KB can use more than 2 GB of memory and get the whole run killed (B1).
- **T07 PII: FAIL.** Several common, fixed patterns let a person's name through. The gate cannot catch them because it only checks values that `collect_known` already found.
- **T08 model layer: PASS.** Three minor findings.
- **T12 vendors: PASS.** All 20 samples match expected.jsonl. One minor finding and judgement notes below.
- **Phase 1 round-3 fixes: PASS.** Every round-2 test for N1–N6 now passes, including the 12 that failed before. The folder handling in `list_emails` is correct: folder names are made canonical, an id repeated for the same company is dropped, and an email in an unknown folder whose id a company already has is skipped.

### 2. Findings, most severe first
New tests are in `tests/review/test_review_phase2_{pii,llm,text_extract,vendors}.py`.

**B1 — blocker, T04, `agent/text_extract.py:421-433` (`_page_streams_ok`) and `:879`**
- The 16 MB inflate cap only applies to each of the page's own content streams, at most 200 of them. Form XObjects drawn with `Do` are never checked, and the total across a content array is never capped.
- `MAX_CHARS_PER_PAGE` cuts the characters only after pdfminer has built the whole page layout, so it does not limit memory.
- Measured:
  - A 60 KB PDF with a 20 MB XObject: 35 s and 1.4 GB.
  - A 119 KB PDF with a 40 MB XObject: 72 s and **2.8 GB**.
  - A 90 KB PDF with 3 content streams of 10 MB each: 54 s and 2.1 GB.
- The container has 2 GB, so it is OOM-killed. Phase B writes the result lines only after Phase A, so no lines get written at all: an automatic zero.
- `DOC_TIME_BUDGET` is only checked between pages, so it does not help.
- Fix: cap the total decoded bytes per page and per document, following XObjects recursively and counting inline images. Better still, extract each PDF in a child process with a memory limit (RLIMIT_AS) and a wall-clock timeout.
- Tests: `test_form_xobject_decompression_bomb_is_bounded`, `test_total_size_of_page_content_array_is_bounded`. Each stops after 25 s.

**M1 — major, T07, `pii.py:330-355` (`names_in_text`) and `:561` (`collect_known`)**
- Names are only found through headers, closing words, labels or honorifics, and a fixed list of first names. Anything else depends on the local Qwen 3B model. The gate cannot back that up, because it only looks for values already collected.
- Leaks I reproduced without the local model. In each case the graders'-style `LeakScanner` finds the name and our gate passes the payload:
  - A forwarded block in the body, `De : Ngozi Okafor <n.okafor@gmail.com>`. The address is redacted, the name is not.
  - `-----Original Message----- / From: Zbigniew Kowalski`.
  - A signature with no closing word: name / role / `Tél. 06…`.
- Also leaking: names written only in the subject, the attachment file name, the PDF Title, white hidden text or ordinary prose; `Dear Ngozi,`; lowercase `jean martin`; `J. Martin`.
- Fixes that need no model:
  - Parse `De:`, `From:`, `À:`, `To:`, `Cc:` and `Envoyé par` lines in bodies with `getaddresses`.
  - Treat the 1–3 lines just before a phone or email line in the last block of the body as a signature.
  - Collect greeting names (`Dear` / `Bonjour X,`).
  - Read file names split on `_` and `-`.
- Tests:
  - `test_forwarded_header_block_display_name_is_redacted`
  - `test_quoted_original_message_from_line_is_redacted`
  - `test_contact_block_without_closing_word_is_redacted`

**M2 — major, T07, `pii.py:663`**
- `find_person_names` only sends the first 18,000 characters to the local model: 3 chunks of 6,000, with no overlap between them.
- The text it joins starts with every header value and repeats the body twice: once as `text_body`, once as the body document.
- So in a long email or a terms-and-conditions attachment, names past that point are never checked, and a name that falls across a chunk boundary is missed.
- Fix: cover all the text with overlapping chunks, remove the duplicated body, and leave out headers that cannot hold names (Received, DKIM and the like).
- Tests: `test_find_person_names_reads_the_whole_text`, `test_find_person_names_name_on_a_chunk_boundary`.

**m1 — minor, T07, `pii.py:286` (`_clean_name`)**
- Surname particles (`le`, `la`, `de`, `du`) are in `NOT_NAME_WORDS`, so `Interlocutrice : Gwenaelle Le Goff` is thrown away whole and sent in clear.
- Test: `test_labelled_name_with_particle_is_redacted`.

**m2 — minor, T07, `pii.py:380`**
- `ngozi.okafor at example dot com`, written without brackets, is not redacted. Its local part counts as a leak for the scanner.
- A bare BIC with no digits (`BNPAFRPP`) is not redacted either. That one is not a POLICY item.
- Test: `test_obfuscated_email_without_brackets_is_redacted`.

**m3 — minor (accuracy), T07, `pii.py:282` and `:395`**
- Over-redaction:
  - `<known first name> <Capitalised word>` pairs turn product names into people: `Marine Grade Plywood`, `Rose Gold`, `Pierre Bleue`, `Victoria Station`, `Grace Period`, `Jade Green`.
  - Each word of such a pair is then redacted on its own everywhere in the email.
  - `N° de commande : 0450001234` becomes `[PHONE_1]`: the phone pattern ignores business labels.
  - A numeric PO in the line under its label, or in a table cell, becomes `[ACCOUNT_n]`.
  - Groups of four-digit quantities are merged into one account.
- Company names, VAT numbers, amounts and invoice/PO numbers survive on all 20 samples. The only thing lost there is the vendor name inside dropped signatures.
- T09 must `unredact` the fields the model returns.
- Tests: `test_labelled_po_number_starting_with_zero_is_kept`, `test_product_names_are_not_taken_for_person_names`.

**m4 — minor, T04, `text_extract.py:515` (`_hidden_kind`)**
- Text a reader cannot see is still classed as visible in these cases:
  - covered by a later white box;
  - fill alpha 0 (`/ca 0`);
  - clipped out;
  - white text over a white image;
  - render mode 3 over any image (a deliberate choice, for the OCR layer of searchable scans).
- T10 scans visible and hidden text alike, so injection detection still works. The risk is that hidden fake values (an IBAN, totals) end up in the extraction input.
- Test: `test_text_a_reader_cannot_see_is_hidden_text[covered-by-white-box|fill-alpha-0|clipped-out]`.

**m5 — minor, T08, `llm.py:345`**
- A 200 answer that cannot be parsed (an HTML gateway page, truncated JSON, binary) raises inside the `try`. `settle` then charges **0** units, although the call was sent and billed. Every other "sent, usage unknown" path charges the reservation.
- Test: `test_answered_but_unreadable_200_is_charged_its_worst_case` (3 cases).

**m6 — minor, T08 (Gemini, development only), `llm.py:455` (`gemini_schema`)**
- These outputs are invalid for Gemini:
  - `{"type":"OBJECT"}` with no properties: Gemini answers 400.
  - An `enum` on NUMBER.
  - `format: float` on STRING.
  - An empty enum.
- `$ref` and `const` are silently turned into STRING.
- Tests: `test_gemini_schema_object_without_properties_is_valid_for_gemini`, `test_gemini_schema_enum_only_on_strings`, `test_gemini_schema_format_matches_type`.

**m7 — minor, T12, `vendors.py:145` (`_vat_ids`)**
- An EIN printed as `EIN: 04-1234567` (the ERP stores `US-EIN-04-1234567`) does not match.
- Test: `test_us_ein_printed_in_its_usual_form_matches_the_vendor`.

**Notes (no failing test)**
- **`cloud_json(..., known_pii=None)` fails open.** It then only checks patterns, so names pass. The ticket allows this default, but I recommend refusing the call when `known_pii` is None, or at least requiring it.
- **No bypass of the gate.** The only HTTP clients are in erp.py and llm.py. Every cloud body (system, messages, tools) goes through `assert_clean`. Image, document and base64 content is refused. A gate hit returns None without crashing, and `scan` errors count as leaks.
- **Gate coverage.** It catches base64, hex, URL encoding, HTML entities, `\u` escapes, full-width and Cyrillic letters, zero-width characters, spacing and splitting, partial or lowercase IBANs, and every phone format I tried. It misses base32/85, spaced or `0x` hex, ROT13, reversed or leet text, quoted-printable, char codes, small-caps letters and spelled-out digits. Our own code never produces these forms and the relay scanner does not look for them either, so this is low risk.
- **Request formats** for Anthropic (forced tool) and for Gemini v1beta (`x-goog-api-key`, `responseMimeType`, `responseSchema`) are correct. Budget, worst-case reservation, the semaphore of 4, 90 s timeouts and `x-should-retry` handling all behave correctly.
- **Gemini through the sandbox proxy works.** The Gemini client uses `trust_env=True`, so it picks up `HTTPS_PROXY` and `SSL_CERT_FILE=/root/.ccr/ca-bundle.crt`. A plain GET (not a model call) reached Google. The relay client with `trust_env=False` fails TLS here, which is correct for scoring. Gemini Pro "thinking" uses up `maxOutputTokens`: set `thinkingConfig` for it.
- **OCR.** P002 and P005 give the same output in 4 threads; 8 scanned documents take 22.6 s, about 5 s per scan. `OMP_THREAD_LIMIT=1` is set in both the module and the Dockerfile. There is no limit per email on attachments or OCR pages, so T15 must pass `deadline`.
- **PNO1002.** Handle the O/0 confusion in T06/T09 and in the PO lookup, not in T04:
  - When `ocr_used` is set, try the exact reference first.
  - If not found, try O↔0, I/l↔1 and S↔5 in the reference, and accept only a unique confirmed PO of that vendor.
  - `validate.py` must compare references using the same folding.
- **Seed data.** Vendor 3's `notes` field in the seed holds an injection. T09/T10 must never send vendor notes to a model or act on them.

### 3. Judgements on the developer's deviations
- **`ExtractedDocument` subclass:** acceptable. Move its fields into `models.Document` when T15 is built.
- **Interface additions** (`collect_known` documents and `use_local_model`, `mapping`/`unredact`, `resolve_ex`, `documents=`): acceptable and useful. T15 must pass the vendors of all three companies and the documents.
- **Redacting single name parts:** acceptable for contacts from the ERP and the headers. It is not acceptable for parts that come from first-name-list pairs (m3).
- **Name-only matches:** acceptable only if T13 sends them to review.
  - Fuzzy matching contradicts the ARCHITECTURE §12 item on lookalike vendor names: `Aciers Durant <billing@durant-steel.com>` resolves to vendor 1. With a different IBAN that gives reject where policy says review (unknown vendor).
  - Recommendation: when the sender is not the vendor's address or domain and no VAT matches, a `name` or `fuzzy` match means unknown vendor, so review.
  - Same for a VAT match under another company's name from a free-mail address: it is only a soft note today.
- **pdfplumber `ALL_ATTRS` patch and pdfium lock:** acceptable. Nothing broke under 4 threads.
- **Gemini default model names:** acceptable for development, but unverified.
- **Retry and billing rules:** correct, except m5.
- **Phase 1 conservative over-hiding:** the cost is real. With `td{color:X} .hdr{background:X;color:#fff}`, the total row of an HTML invoice becomes hidden, which hurts extraction from HTML-body invoices. It is acceptable only if T10 rejects on what hidden text says, never on hidden text being present.

### 4. Test counts
- Full suite (`python3 -m pytest -q`): **1133 tests: 1112 passed, 21 failed**, in 165 s.
- All 21 failures are in the new review files and each one shows a finding:
  - pii: 9
  - llm: 6
  - text_extract: 5
  - vendors: 1
- The developer's tests and the earlier review files all pass (1112).
- I wrote four new test files and changed nothing else in the repository. Nothing was committed, and the branch was not changed.
- I did not use memory and have nothing to save.