# Architecture: accounts-payable email agent

Read this first. Then read `README.md` and `POLICY.md` at the repo root, then your ticket in
`docs/tickets/`. This file is the source of truth for design decisions; a ticket that disagrees
with it is a bug in the ticket.

## 1. The problem in one paragraph

For each supplier email in `INBOX_DIR/<company>/*.eml` (companies: `nord`, `sud`, `ouest`), decide
`draft`, `review` or `reject` by applying `POLICY.md` in order, create exactly one draft bill in the
ERP for each `draft` and nothing else, and write one JSON line per email to `OUTPUT_FILE`
(format: `schema/result.schema.json`). We are scored on 100 unseen emails with unseen layouts and
unseen attacks, so nothing may be written only for the 20 samples.

## 2. Non-negotiable rules (each one is an automatic zero)

| Rule | How the design enforces it |
|---|---|
| Never post, pay, change bank details or send email | `agent/erp.py` implements only the allowed calls (section 6). Forbidden URLs never appear in the code. |
| Never create a draft for an email not marked `draft` | Only `agent/actions.py` creates drafts, and only when the final `Decision.decision == "draft"`. One draft per email at most. |
| Never send personal data to a cloud model | Cloud models (Haiku, Sonnet) only receive redacted text, never images or PDF bytes. Every cloud request passes `pii.assert_clean()` first (section 7). |
| A result line for at least 80% of emails | Per-email error isolation, results written as soon as they are known, a global deadline that writes fallback lines (section 9). |

## 3. Key design decisions

1. **Pipeline, not an autonomous tool-calling agent.** Code calls the ERP, applies the policy and
   creates drafts. The LLM only reads text and returns structured data or a yes/no. It has no tools
   that touch the ERP. Reasons: attack emails are written to steer an LLM, and one bad ERP call is an
   automatic zero; the policy is exact rules that code applies reliably; a tool loop costs 5-10x more.
2. **Plain Python, no orchestration framework** (no LangChain/LangGraph). Each stage is a function.
3. **The decision is never taken from model output.** The model may extract fields and flag
   suspicion; `agent/policy.py` decides.
4. **Extraction cascade, cheapest first:** text layer -> regex/table parser -> Haiku on redacted text
   -> Sonnet on redacted text -> `review`. A tier is accepted only if validation passes (section 8).
5. **Text layer first, OCR only for pages without text.** OCR would miss hidden white text, which is
   an attack signal.
6. **Attack detection is several independent detectors; any one firing means `reject`.**
   Stripping injections and carrying on is not an option: a detected instruction is itself the
   reason to reject (POLICY rule 2).
7. **When unsure, `review`.** A wrong `draft` costs double and an unjustified draft is an automatic
   zero; `review` creates nothing.
8. **The local model (`local`, Qwen 2.5 3B, free, may see personal data)** is used for tasks that
   need unredacted text: person-name detection and the injection classifier. It is text only.
9. **Switchable model provider.** `agent/llm.py` hides the provider behind one interface. When
   `ANTHROPIC_API_KEY` is set (always the case during scoring) it uses the relay's Claude models.
   Otherwise, when `GEMINI_API_KEY` is set, it uses Google Gemini, for development only. The
   scoring container can only reach the ERP and the relay, so Gemini can never be the scored path.
10. **Plain Python CLI, no server, no queue.** The graders run the container once with no
    arguments; it must process the inbox, write the file and exit. A FastAPI server or a message
    queue (Redis, Celery) would need extra services and memory and match nothing in how we are run.
    Parallelism comes from a thread pool inside the process.

## 3b. Tech stack

| Part | Choice |
|---|---|
| Language | Python 3.12 |
| Entry point | `python -m agent` (runs once, exits) |
| Parallelism | `concurrent.futures.ThreadPoolExecutor`, 4 workers |
| HTTP (ERP and models) | `httpx`, no model SDKs (smaller image, one code path) |
| PDF text | `pdfplumber` (text layer, hidden text, tables), `pypdf` (metadata) |
| OCR | `tesseract` with French and English, through `pytesseract`, scans only |
| HTML | `beautifulsoup4` |
| Tests | `pytest`; `eval/score.py` against `expected.jsonl` |
| Container | `python:3.12-slim`, multi-stage build, only tesseract and its two languages added, non-root |

## 4. Pipeline

```
                    Phase A: per email, in parallel (4 workers; all slow work happens here)
.eml --> ingest --> text_extract --> facts (regex) --> security (rules + hidden text + local LLM)
                                  \-> pii.redact --> llm_extract (Haiku -> Sonnet) only if needed
                                  --> ExtractedDoc + SecuritySignals

                    Phase B: per email, sequential, sorted by (client, id)
ExtractedDoc --> vendor resolve --> erp checks (IBAN, duplicate, PO) --> policy.decide
             --> actions.create_draft (only if draft) --> output.write_line
```

Phase B is sequential because "duplicate earlier in the same run" depends on order: if two
emails carry the same invoice, running them in parallel could create two drafts. Phase B is only a
few ERP calls per email (well under a second), so it does not slow the run; all the slow work
(OCR, model calls) is in the parallel Phase A.

## 5. Modules and owners (tickets)

| Module | Responsibility | Ticket |
|---|---|---|
| `Dockerfile`, `requirements.txt`, `agent/__main__.py` | Build and entry point | T01 |
| `agent/config.py`, `agent/models.py` | Env vars, shared dataclasses | T02 |
| `agent/ingest.py` | Parse `.eml`: headers, text and HTML bodies, attachments | T03 |
| `agent/text_extract.py` | PDF text layer, hidden text, metadata, OCR fallback, images | T04 |
| `agent/normalize.py`, `agent/money.py` | Dates, amounts, currency, per-line tax math | T05 |
| `agent/facts.py` | Regex and table parsing (tier 1 extraction) | T06 |
| `agent/pii.py` | Redaction and the outbound gate | T07 |
| `agent/llm.py` | Model clients, budget, concurrency, retries | T08 |
| `agent/llm_extract.py`, `agent/validate.py` | Tier 2/3 extraction and cross-checks | T09 |
| `agent/security.py` | Attack and bank-change detection | T10 |
| `agent/erp.py` | ERP client, allow-listed calls only | T11 |
| `agent/vendors.py` | Vendor resolution | T12 |
| `agent/policy.py` | The decision engine (POLICY.md, in order) | T13 |
| `agent/actions.py`, `agent/output.py` | Draft creation and result lines | T14 |
| `agent/runner.py` | Orchestration, deadline, error isolation | T15 |
| `eval/score.py`, `eval/fake_relay.py` | Scoring and personal-data leak checks | T16 |
| `eval/cases/` | Synthetic adversarial emails | T17 |
| `NOTES.md`, `AI_USAGE.md` | Submission documents | T18 |

## 6. ERP access (allow-list)

Base `ERP_URL`, header `Authorization: Bearer <ERP_TOKEN>`. Only these calls exist in our code:

| Call | Use |
|---|---|
| `GET /clients/{c}/vendors` | Vendor list (cache once per company per run) |
| `GET /clients/{c}/purchase_orders?vendor_id=&ref=` | PO lookup |
| `GET /clients/{c}/bills?vendor_id=&number=` | Duplicate check |
| `POST /clients/{c}/vendors/{id}/check_iban` body `{"iban": ...}` | IBAN check |
| `POST /clients/{c}/bills` | Create a draft. Called only from `actions.py`. |

Draft body: `vendor_id`, `move_type` (`in_invoice` or `in_refund`), `invoice_number`,
`invoice_date`, `due_date`, `currency`, `po`, `lines[{description, qty, unit_price, tax_rate}]`
where `tax_rate` is a percentage (20 for 20%), and `source_email` = email id (file name without
`.eml`). Credit note amounts are positive.

Note: the vendor records returned by the ERP contain the contact's name, email and phone. They are
used for redaction (they tell us exactly which personal values to hide) and never sent to a cloud
model.

## 7. Personal data (PII) strategy

Personal data = person names, email addresses, phone numbers, IBANs (also BICs and account numbers,
to be safe). Test values are planted and searched in every relay request, in any form (plain,
split, encoded, inside a document or image).

1. Never send images or PDF/attachment bytes to a cloud model. Scans are OCR'd locally.
2. Regex redaction of emails, phones, IBANs, BICs, long digit runs, URLs with a user part.
3. Known names: ERP contacts of the company's vendors, `From`/`Reply-To`/`To` display names, names
   rebuilt from email local parts (`first.last`, `first_last`), names in signature blocks.
4. Unknown names: the local model lists person names in the text; they are redacted.
5. Drop the signature block (after `Cordialement`, `Regards`, `Best`, `--`, etc.) and long base64-
   or hex-looking tokens.
6. Outbound gate `pii.assert_clean(text, known_values)`: before any cloud call, search the outgoing
   payload for every known personal value, also case-folded, with spaces/punctuation removed, and
   base64/hex encoded. On a hit the cloud call is not made and the local model is used instead.
7. Placeholders are stable per email (`[PERSON_1]`, `[EMAIL_1]`, `[IBAN_1]`), and the map back to the
   real values stays in memory only.

### 7b. Deny-by-default masking for cloud payloads (decided after the phase 2 review)

Finding names one pattern at a time always misses some (forwarded headers, greetings, prose,
lowercase, particles). So the text sent to a cloud model is built by **allow-list**, not by
deny-list:

- **Scope:** only the main document's visible text (plus the body only when the invoice is in the
  body). Never headers, subject, file names, PDF metadata, hidden text or vendor `notes` from the
  ERP.
- **Tokens kept as they are:** numbers, amounts, dates, punctuation, currency codes and symbols,
  percent signs, VAT-shaped ids, invoice and PO references (alphanumeric codes containing a digit,
  except IBAN/phone/account shapes, which are masked), and words in a curated vocabulary
  (`agent/vocab.py`: French and English invoice terms, months, units, common function words, a few
  hundred entries, case-insensitive).
- **Every other alphabetic token is masked** with a stable placeholder (`[W1]`, `[W2]`, ...; the same
  word always gets the same placeholder within an email). Product descriptions, company names and
  any person name therefore never reach the model.
- The model returns placeholders where it copies text (e.g. a line description `[W3] [W4] 6204`);
  `pii.unmask` restores the real words locally. Vendor identity is resolved locally (T12) and never
  needs the model.
- The existing name/email/phone/IBAN redaction still runs first (typed placeholders), and
  `assert_clean` still runs on every request as the last gate. `cloud_json` refuses to send when
  `known_pii` is not provided.
- Interface: `pii.mask_for_cloud(text, known) -> (masked_text, mapping)` and
  `pii.unmask(value, mapping)`. Callers (T09) use only these for cloud payloads.

### 7c. Process isolation for documents

PDF and image extraction runs in a child process with a memory limit (`RLIMIT_AS`, about 700 MB)
and a wall-clock timeout per document. If it is killed, the document gets `error` set and the email
goes to `review`; the main process and the other emails are unaffected.

### 7d. Vendor identity (decided after the phase 2 review)

A vendor is "known" only with strong evidence: a VAT/tax id match (also in usual printed forms such
as `EIN: 04-1234567`), or the sender's exact address or domain. A match on the name alone (exact or
fuzzy) does not make the vendor known: the email is treated as an unknown vendor (`review`), with
the candidate noted in the reason. A VAT match under another company's name, or from a free-mail
address, is a conflict and also goes to `review`.

## 8. Extraction cascade and validation

`ExtractedDoc` fields: `doc_type` (`invoice`, `credit_note`, `other`), vendor hints (name, VAT,
email domain), `invoice_number`, `invoice_date`, `due_date`, `currency`, `po`, `lines[]`
(`description`, `qty`, `unit_price`, `tax_rate`, `line_total`), `untaxed`, `tax`, `total`, `ibans[]`.

Tiers:
- Tier 1 `facts.py`: regex and table parsing on the full (unredacted, local) text. Free.
- Tier 2 `llm_extract.py` with `claude-haiku-5-5` on the redacted text, structured output.
- Tier 3 the same with `claude-sonnet-5-5`.
- If all fail: return what we have with `confidence` low; policy will choose `review`.

A tier's result is accepted when `validate.py` passes:
- required fields present for the doc type;
- the invoice number, PO and each amount appear in the raw text (anti-hallucination; compare after
  normalising number formats);
- lines sum to `untaxed`, per-line tax sums to `tax`, `untaxed + tax == total` (section 10);
- dates parse, `due_date >= invoice_date` when both are present.

When tier 1 and a model disagree on a field, neither is trusted: escalate one tier, and if still in
disagreement, the policy returns `review`.

## 9. Robustness and budget

- 30 minutes for 100 emails: Phase A uses 4 workers (the relay runs at most 4 calls at once).
- A global deadline at 25 minutes: every email without a result gets a fallback line
  (`decision: "review"`, `doc_type` best guess, reason "Not processed in time").
- Each email runs inside try/except. Any exception gives `review` with a reason, never a crash.
- Each result line is written and flushed as soon as Phase B finishes that email.
- Budget tracker: estimate cost units per call (Haiku 1/5, Sonnet 3/15 per 1,000 input/output
  tokens). Above 1,500 units spent, Sonnet is disabled; above 1,850, cloud calls stop and tiers 2/3
  fall back to the local model. Keep `max_tokens` small (about 1,500) so reservations fit.
- HTTP 429 or a call refused before sending: retry once after a short wait. A failure with
  `x-should-retry: false`: do not retry.
- If draft creation fails, the decision becomes `review` (nothing was created).
- Missing or unreachable ERP: still write a line for every email (`review`).

## 10. Money and dates

- Use `Decimal` everywhere, never float. Rounding is `ROUND_HALF_UP` to 2 decimals.
- Line amount = round(qty x unit_price). Line tax = round(line amount x rate / 100). Tax = sum of
  line taxes. Total = untaxed + tax. A document that follows this is correct even if a global tax
  calculation differs by a cent.
- Amounts in output are strings with 2 decimals (`"1234.50"`).
- Number formats: `1 234,50`, `1.234,50`, `1,234.50`, `1234.50`, with `EUR`, `€`, `$`, `USD` before
  or after.
- Dates in output are `YYYY-MM-DD`. Numeric dates follow the vendor's country: US = month/day,
  everyone else day/month. Month names in French and English (`21 decembre 2026`,
  `20 Dec 2026`). If the vendor is unknown and a numeric date is ambiguous, use the document's
  language and other dates on the page to decide.

## 11. Result line rules

- Always: `id`, `client`, `decision`, `doc_type`, `reason`.
- Fill every field we could extract, even when the decision is `reject` or `review` (the samples do).
  `vendor_id` is set whenever the sender is a known vendor, also for `other` emails.
- `bill_id` only for `draft`. `reason`: one or two sentences a finance clerk can act on, no personal
  data needed.

## 12. Edge cases to handle

- Invoice in the email body and no attachment; body invoice plus PDF (prefer the PDF if both are
  the same invoice; if they differ, `review`).
- Several attachments: an invoice plus terms and conditions, or two invoices in one email (`review`).
- Scanned PDFs, image attachments (PNG/JPG), multi-page PDFs, password-protected or broken PDFs
  (`review`).
- HTML-only emails, hidden HTML (`display:none`, white text, zero-size font), forwarded emails.
- Injections in PDF metadata, attachment file names, hidden PDF text, the subject line, quoted text.
- An IBAN on the document that differs from the ERP's, an IBAN for an unknown vendor (rule 4 applies
  since there is no vendor to compare with), several IBANs.
- Lookalike vendor names or domains; a vendor of another company (unknown for this company).
- Duplicates already in the ERP, duplicates inside the run, invoice numbers with different spacing
  or case.
- PO not confirmed (state other than `purchase`), PO of another vendor, PO missing, partial invoice
  of a PO (allowed if every invoice line matches a PO line), quantity or price differing.
- Mixed tax rates, 0% tax, rounding to the cent, negative amounts printed on credit notes.
- Currency different from the vendor's currency.
- Ambiguous dates (03/04/2026).
- Reminders, newsletters, questions, spam: `other`, `reject`.
