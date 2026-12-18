"""OCR_COMMAND adapter: runs the agent's real extraction on one invoice image and prints JSON.

    OCR_COMMAND='python3 adapter.py --image {image}' python3 test.py
    OCR_COMMAND='python3 adapter.py --force-llm --image {image}' python3 test.py

Steps (the same code the agent runs on an email attachment):
1. the image is attached to a minimal email and read by text_extract (tesseract OCR, fra+eng);
2. tier 1: regex and table rules (facts.extract_facts), checked by validate;
3. if tier 1 is not validated (or with --force-llm), the cloud model is called through
   llm_extract with the same masking (no personal data leaves in readable form).
   Provider: Claude when ANTHROPIC_API_KEY is set, else Gemini when GEMINI_API_KEY is set.
Diagnostics go to stderr; stdout holds only the JSON object.
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from agent import facts, ingest, llm, llm_extract, pii, text_extract  # noqa: E402
from agent.models import ExtractedDoc  # noqa: E402


def _email_bytes(image: Path) -> bytes:
    msg = MIMEMultipart()
    msg["From"] = "factures@supplier.example"
    msg["To"] = "compta@atelier-nord.example"
    msg["Subject"] = "Invoice / Facture"
    msg.attach(MIMEText("Please find our invoice attached.\n", "plain", "utf-8"))
    sub = "png" if image.suffix.lower() == ".png" else "octet-stream"
    att = MIMEApplication(image.read_bytes(), sub)
    att.replace_header("Content-Type", f"image/{image.suffix.lower().lstrip('.') or 'png'}")
    att.add_header("Content-Disposition", "attachment", filename=image.name)
    msg.attach(att)
    return msg.as_bytes()


def _money(v):
    return None if v is None else f"{v:.2f}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--image", required=True)
    ap.add_argument("--force-llm", action="store_true", help="always use the cloud model (skip tier 1)")
    args = ap.parse_args()
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)

    image = Path(args.image)
    em = ingest.parse_email_bytes(_email_bytes(image), email_id=image.stem.replace(".", "_"), client="nord")
    docs = text_extract.extract_documents(em)
    tier1 = facts.extract_facts(em, docs)
    # --force-llm: every amount, date and number must come from the model. The vendor name is
    # kept from the local reading, as in the agent: names are masked before any cloud call, so the
    # model never sees them (the agent identifies the vendor locally, by VAT number or sender).
    start = tier1 if not args.force_llm else ExtractedDoc(doc_type="invoice", vendor_name=tier1.vendor_name)
    sent = []
    client = llm.get_client()
    orig = client._post

    def spy(http, url, headers, body):
        sent.append(len(body))
        return orig(http, url, headers, body)

    client._post = spy
    t0 = time.time()
    out = llm_extract.extract(em, docs, start, None,
                              known_factory=lambda: pii.collect_known(em, [], documents=docs, use_local_model=False))
    print(f"[adapter] {image.name}: tier1_validated={tier1.validated} final_tier={out.tier} "
          f"validated={out.validated} model_calls={len(sent)} provider={llm.provider_name() if hasattr(llm, 'provider_name') else ''} "
          f"secs={time.time() - t0:.1f} problems={out.problems[:3]}", file=sys.stderr)
    print(json.dumps({
        "vendor": out.vendor_name,
        "invoice_number": out.invoice_number,
        "invoice_date": out.invoice_date,
        "currency": out.currency,
        "subtotal": _money(out.untaxed),
        "tax": _money(out.tax),
        "total": _money(out.total),
        "document_type": out.doc_type,
        "tier": out.tier,
        "validated": out.validated,
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
