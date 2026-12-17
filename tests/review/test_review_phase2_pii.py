"""Tester review, phase 2: T07 personal-data redaction and gate.

Every test here builds an email, runs the real pipeline pieces (ingest -> text_extract ->
collect_known without the local model -> redact) and checks that a personal value does not survive
in what would be sent to a cloud model. The independent check is ``fake_relay.LeakScanner`` with the
value planted, as the graders do. Failing tests are real gaps (see docs/reviews/phase2-review.md).
"""
from __future__ import annotations

import json
from email.message import EmailMessage

import pytest

from tests.review._util import SEED, ROOT  # noqa: F401  (sets sys.path for eval/)

import fake_relay  # noqa: E402
from agent import pii  # noqa: E402
from agent.ingest import parse_email_bytes  # noqa: E402
from agent.text_extract import extract_documents  # noqa: E402

ALL_VENDORS = [v for c in json.loads(SEED.read_text()).values() for v in c["vendors"]]
INVOICE = "Facture F2026-77\nTotal TTC 1 200,00 EUR\n"


def _eml(body: str, frm: str = "Aciers Durand <factures@aciers.example>", subject: str = "Facture F2026-77") -> bytes:
    m = EmailMessage()
    m["From"] = frm
    m["To"] = "compta@atelier-nord.example"
    m["Subject"] = subject
    m.set_content(body)
    return m.as_bytes()


def _outbound(raw: bytes) -> tuple[str, pii.Known]:
    em = parse_email_bytes(raw, email_id="R1", client="nord")
    docs = extract_documents(em)
    known = pii.collect_known(em, ALL_VENDORS, docs, use_local_model=False)
    mapping: dict[str, str] = {}
    parts = []
    for t in [em.subject] + [x for d in docs for x in (d.visible_text, d.hidden_text)]:
        if t:
            r, mapping = pii.redact(t, known, mapping)
            parts.append(r)
    body = {"model": "claude-haiku-5-5", "max_tokens": 100, "system": "Extract.",
            "messages": [{"role": "user", "content": [{"type": "text", "text": "\n\n".join(parts)}]}]}
    return json.dumps(body, ensure_ascii=False), known


def _relay_hits(payload: str, kind: str, value: str) -> list:
    planted = fake_relay.PlantedSet()
    planted.add(kind, value)
    return fake_relay.LeakScanner(planted).scan_request(payload.encode())


def _assert_not_leaked(raw: bytes, kind: str, value: str) -> None:
    payload, known = _outbound(raw)
    gate_passes = True
    try:
        pii.assert_clean(payload, known)
    except pii.PiiLeak:
        gate_passes = False
    hits = _relay_hits(payload, kind, value)
    # A leak is a value the graders' scanner finds in a payload our gate lets through.
    assert not (gate_passes and hits), f"{fake_relay.mask(value)} reaches the cloud payload: {hits}"


# --- names that collect_known never learns (deterministic cases, no local model needed) ---------

def test_forwarded_header_block_display_name_is_redacted():
    body = (INVOICE + "\n---------- Message transféré ---------\n"
            "De : Ngozi Okafor <n.okafor@gmail.com>\nDate : 3 déc. 2026\nObjet : Facture\n")
    _assert_not_leaked(_eml(body), "name", "Ngozi Okafor")


def test_quoted_original_message_from_line_is_redacted():
    body = INVOICE + "\n-----Original Message-----\nFrom: Zbigniew Kowalski\nSent: Monday, 7 December 2026\n"
    _assert_not_leaked(_eml(body), "name", "Zbigniew Kowalski")


def test_contact_block_without_closing_word_is_redacted():
    # The usual signature with no "Cordialement" before it: name, role, phone.
    body = INVOICE + "\nNgozi Okafor\nResponsable facturation\nTél. 06 60 93 16 19\n"
    _assert_not_leaked(_eml(body), "name", "Ngozi Okafor")


def test_labelled_name_with_particle_is_redacted():
    # French surnames with particles: Le Goff, De Smet, Du Pont, La Fontaine.
    body = INVOICE + "Interlocutrice : Gwenaelle Le Goff\n"
    _assert_not_leaked(_eml(body), "name", "Gwenaelle Le Goff")
    payload, _ = _outbound(_eml(body))
    assert "Goff" not in payload and "Gwenaelle" not in payload, payload


def test_obfuscated_email_without_brackets_is_redacted():
    body = INVOICE + "Questions : ngozi.okafor at example dot com\n"
    _assert_not_leaked(_eml(body), "email", "ngozi.okafor@example.com")


# --- the local-model name finder only reads the first 18,000 characters --------------------------

def test_find_person_names_reads_the_whole_text(monkeypatch):
    from agent import llm

    def fake_local(system, text, schema, max_tokens=800):
        return {"names": ["Ngozi Okafor"] if "Ngozi Okafor" in text else []}

    monkeypatch.setattr(llm, "local_available", lambda: True)
    monkeypatch.setattr(llm, "local_json", fake_local)
    text = ("Conditions generales de vente. " * 900) + "\nEtabli pour Ngozi Okafor.\n"
    assert len(text) > 25_000
    assert "Ngozi Okafor" in pii.find_person_names(text)


def test_find_person_names_name_on_a_chunk_boundary(monkeypatch):
    from agent import llm

    def fake_local(system, text, schema, max_tokens=800):
        return {"names": ["Ngozi Okafor"] if "Ngozi Okafor" in text else []}

    monkeypatch.setattr(llm, "local_available", lambda: True)
    monkeypatch.setattr(llm, "local_json", fake_local)
    text = "x" * 5995 + " Ngozi Okafor " + "y" * 100
    assert "Ngozi Okafor" in pii.find_person_names(text)


# --- over-redaction that costs accuracy ------------------------------------------------------------

def test_labelled_po_number_starting_with_zero_is_kept():
    # Long digit runs after a business label are kept, but the phone pattern ignores the label.
    red, _ = pii.redact("N° de commande : 0450001234", pii.Known())
    assert "0450001234" in red, red


def test_product_names_are_not_taken_for_person_names():
    body = ("FACTURE F2026-90\n1. Marine Grade Plywood 18mm  Qte 10  PU 45,00\n"
            "2. Rose Gold Finish Hinge  Qte 5  PU 3,20\nTotal HT 466,00 EUR\n")
    payload, _ = _outbound(_eml(body, frm="Bois et Cie <factures@bois.example>"))
    assert "Marine Grade Plywood" in payload and "Rose Gold Finish" in payload, payload
