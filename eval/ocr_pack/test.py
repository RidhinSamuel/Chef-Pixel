"""
Chef-Pixel scanned-invoice OCR regression tests.

Quick start:
    python test.py

With an OCR adapter/CLI:
    OCR_COMMAND='python your_ocr_cli.py --input {image}' python test.py

The command must print one JSON object to stdout with keys such as:
vendor, invoice_number, invoice_date (YYYY-MM-DD), currency,
subtotal, tax, total, document_type (invoice or credit_note).

This harness intentionally does not assume the repository's internal module names.
It always validates the fixture pack; OCR assertions run when OCR_COMMAND is set.
"""
from pathlib import Path
import json, os, shlex, subprocess, sys
from decimal import Decimal

ROOT = Path(__file__).resolve().parent
CASES = json.loads((ROOT / "ground_truth.json").read_text(encoding="utf-8"))

FIELD_ALIASES = {
    "vendor": ("vendor", "vendor_name", "supplier"),
    "invoice_number": ("invoice_number", "number", "document_number"),
    "invoice_date": ("invoice_date", "date", "date_issue"),
    "currency": ("currency",),
    "subtotal": ("subtotal", "untaxed_amount", "amount_untaxed"),
    "tax": ("tax", "tax_amount", "amount_tax"),
    "total": ("total", "total_amount", "amount_total"),
    "type": ("document_type", "type", "move_type"),
}

def get_value(payload, field):
    for key in FIELD_ALIASES[field]:
        if key in payload:
            value = payload[key]
            if field == "type":
                value = str(value).lower()
                return "credit_note" if value in ("credit_note", "in_refund", "avoir") else "invoice"
            return value
    return None

def norm_amount(value):
    if value is None:
        return None
    s = str(value).strip().replace(" ", "").replace(",", ".")
    for symbol in ("€", "$", "£", "₹"):
        s = s.replace(symbol, "")
    try:
        return Decimal(s).quantize(Decimal("0.01"))
    except Exception:
        return s

def validate_fixtures():
    errors = []
    for case in CASES:
        image = ROOT / case["image"]
        if not image.is_file():
            errors.append(f'{case["id"]}: missing image {case["image"]}')
        elif image.stat().st_size < 1000:
            errors.append(f'{case["id"]}: image unexpectedly small')
    if errors:
        raise AssertionError("\\n".join(errors))
    print(f"PASS: {len(CASES)} invoice image fixtures exist")

def run_ocr_case(case, command):
    image = ROOT / case["image"]
    rendered = command.replace("{image}", str(image))
    proc = subprocess.run(shlex.split(rendered), capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        raise RuntimeError(f'{case["id"]}: OCR command failed: {proc.stderr[-1000:]}')
    try:
        actual = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise AssertionError(f'{case["id"]}: OCR stdout must be a JSON object: {proc.stdout[:500]}') from exc

    failures = []
    for field in FIELD_ALIASES:
        expected = case.get(field)
        got = get_value(actual, field)
        if field in ("subtotal", "tax", "total"):
            expected, got = norm_amount(expected), norm_amount(got)
        if expected is None:
            # Missing printed fields must not be hallucinated.
            if got not in (None, ""):
                failures.append(f"{field}: expected empty, got {got!r}")
        elif str(got).strip().casefold() != str(expected).strip().casefold():
            failures.append(f"{field}: expected {expected!r}, got {got!r}")
    return failures

def main():
    validate_fixtures()
    command = os.getenv("OCR_COMMAND")
    if not command:
        print("SKIP: OCR_COMMAND is not set; fixture validation completed.")
        print("Set OCR_COMMAND to your OCR adapter command to run field-level assertions.")
        return 0
    failed = 0
    for case in CASES:
        try:
            errors = run_ocr_case(case, command)
            if errors:
                failed += 1
                print(f'FAIL: {case["id"]}: ' + "; ".join(errors))
            else:
                print(f'PASS: {case["id"]}')
        except Exception as exc:
            failed += 1
            print(f'ERROR: {case["id"]}: {exc}')
    print(f"\\nResult: {len(CASES)-failed}/{len(CASES)} passed")
    return 1 if failed else 0

if __name__ == "__main__":
    sys.exit(main())
