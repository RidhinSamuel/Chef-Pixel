Chef-Pixel OCR test pack

Contents:
- test.py: fixture validator and optional OCR command regression harness
- ground_truth.json: expected extracted fields for each synthetic invoice
- images/: 8 synthetic invoice scans (clean, Indian currency, French separators,
  credit note, blur, low contrast, rotation, and missing date)

Run:
    python test.py

To connect your OCR implementation, set OCR_COMMAND. The command receives the
image path by replacing {image} and must print a JSON object to stdout.
Example:
    OCR_COMMAND='python your_adapter.py --image {image}' python test.py

Expected JSON fields are documented in test.py. Dates must be ISO YYYY-MM-DD.
Amounts are compared numerically to two decimal places.

Important:
These are OCR extraction tests, not policy/ERP acceptance tests. The Chef-Pixel
policy separately requires purchase-order matching, vendor/IBAN checks,
duplicate detection, and safe draft/review/reject decisions. Do not treat
successful OCR as authorization to create an ERP draft.
