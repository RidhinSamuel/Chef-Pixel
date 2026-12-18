# Notes

## Design

The agent is a **workflow agent**: it reads each email, uses LLMs where rules are not enough,
decides by `POLICY.md`, and acts in the ERP, all without a human. Its steps run in a fixed order
that the code controls. The LLM reads text and returns fields; it is never handed ERP tools.
I chose this over a free tool-calling loop because the inputs are hostile: an email cannot talk the
agent into a forbidden ERP call when the model holds no tool that could make one. The behaviour is
also predictable, cheap in cost units, and testable.

- **Phase A, in parallel (4 threads):** parse the `.eml`, extract text (text layer first, OCR with
  tesseract only for scans), read fields with regex and table rules, resolve the vendor, run the
  security checks.
- **Model fallback, only when regex cannot validate a field:** Haiku first, then Sonnet, then
  `review`. Every value a model returns must appear in the raw text, and the totals must add up.
- **Phase B, in order:** apply `POLICY.md` rules in order, create a draft only for `draft`, and
  write each result line at once.
- **Safety:**
  - The ERP client only allows the read endpoints, `check_iban` and draft creation.
  - Every draft payload is validated before it is sent.
  - Text sent to a cloud model is masked deny-by-default: only allow-listed words pass, and names,
    emails, phones and IBANs become placeholders that are restored locally.
  - PDFs and images are extracted in a child process with memory and time limits.
  - Instructions are detected in French and English, including hidden HTML or PDF text,
    zero-width characters and letter-spaced text.
  - Every IBAN is checked against the ERP.
- **Reliability:**
  - A global deadline writes a `review` fallback line for any unfinished email.
  - A draft is never started without its full 60-second budget left.

Details: `docs/ARCHITECTURE.md`. How to run: `HOW_TO_RUN.md`.

## What I measured

- **Sample run, no model:** 20/20 lines; decisions 40/40, fields 25/25, attacks 15/15, ERP 10/10.
  About 6 s and 0 cost units. Regex validated every sample, so no model call was needed.
- **Same run with Gemini enabled:** the same 90/90 and 0 units.
- **OCR on real scans:** two samples are scanned PDFs (P002, P005). Tesseract read both, and every
  field (number, dates, amounts, PO, vendor) and every draft line matched `expected.jsonl`, with no
  model. Only these two real scans exist in the kit, so OCR is tested on a small set.
- **Model path:** I had no access to your Claude relay, so I tested the model path against the real
  Gemini API instead (the same prompts, schema checks and masking). The Claude request format was
  tested only against a local fake relay.
- **Forced model extraction on the 18 bills (Gemini):** every field correct on the emails it
  validated, except one OCR `O`/`0` confusion in a PO number. No personal data was found in any of
  the 38 requests.
- **Extra OCR pack (8 synthetic scans: blur, low contrast, rotation, INR, French decimals, credit
  note, missing date):** all fields correct (8/8). 6 of 8 now validate with regex alone (0 cost
  units); the other two correctly stay in review (one prints a wrong line amount, one has no date).
- **Second security layer (model behind the regex rules):** 10 paraphrased attacks in French and
  English that no regex rule catches, plus 4 normal texts. With a real model (Gemini, standing in
  for the local model) as the classifier: 10/10 attacks rejected and 4/4 normal texts drafted, in
  three runs in a row. A model flag counts only with a verbatim quote from the email; a model can
  add a rejection but never approve.
- **Tests:** about 1,650 tests. They include 53 adversarial end-to-end scenarios (split, hidden and
  zero-width instructions, CSS tricks, bank changes, many IBANs, payload bypass, a hanging ERP), 62
  scenarios run once in French and once in English, orders to delete or overwrite data (rejected,
  though the ERP client has no delete or update call to carry them out), decompression bombs, PII leak checks and the
  forbidden-endpoint guards.
- **Docker image:** rebuilt from scratch (no cache), 426 MB unpacked, Python 3.12, tesseract
  eng+fra, non-root. Run on the 20 samples under `--cpus 2 --memory 2g --pids-limit 512 --cap-drop
  ALL --read-only` with the mock ERP and a fake relay: 20/20 lines, 90/90, 6 s, 0 cost units,
  0 leaks.

## Expected score on the 100 unseen emails

About **75–85 / 100**. Decisions, attacks and ERP actions should hold up well because they come
from deterministic rules. The risks:
- layouts my regex does not know, which then rely on the model path; that path was tested with
  Gemini, not with Claude through your relay;
- attack wordings my rules do not cover (the local classifier is the backstop; I could only test it
  with Gemini in its place, not with your local model);
- fields lost to OCR on poor scans.

When unsure, the agent chooses `review` rather than `draft`, because a wrong draft costs double.

## With more time

- Test against the real Claude relay and tune the prompts and budget split between Haiku and
  Sonnet.
- Build a larger synthetic set: more layouts, credit notes, scans, multi-attachment emails and
  attacks. Measure precision and recall of the attack detector on it.
- Make OCR better on poor scans (deskew, per-field re-OCR) and fix `O`/`0` confusion in references.
