import re

import pytest

from agent import facts, llm, llm_extract, pii
from tests._p3 import body_email, doc_email

ODD = ("Aciers Durand SA\nFACTURE F2026-9999 du 19 decembre 2026\nCommande PN01009\nSteel sheet 2mm\n7\n48.5\n"
       "339,50\nPallet transport\n7\n185.0\n1 295,00\nSous-total HT 1 634,50 EUR\nTVA 20% 326,90 EUR\nTOTAL TTC 1 961,40 EUR")
ANSWER = {"doc_type": "invoice", "invoice_number": "F2026-9999", "invoice_date": "19 decembre 2026", "due_date": "",
          "currency": "EUR", "po": "PN01009", "untaxed": "1 634,50", "tax": "326,90", "total": "1 961,40",
          "tax_rate": "20", "lines": [
              {"description": "[W1] [W2] 2mm", "qty": "7", "unit_price": "48.5", "line_total": "339,50"},
              {"description": "[W3] [W4]", "qty": "7", "unit_price": "185.0", "line_total": "1 295,00"}],
          "instructions_seen": []}


def fake_mask(text, known):
    mapping, rev = {}, {}
    vocab = {"facture", "du", "decembre", "commande", "sous-total", "ht", "tva", "total", "ttc", "eur"}

    def rep(m):
        w = m.group(0)
        if w.lower() in vocab or any(c.isdigit() for c in w):
            return w
        rev.setdefault(w, f"[W{len(rev) + 1}]")
        mapping[rev[w]] = w
        return rev[w]
    masked = re.sub(r"[A-Za-z][\w'-]*", rep, text)
    LAST_MAPPING.clear()
    LAST_MAPPING.update(mapping)
    return masked, mapping


LAST_MAPPING: dict = {}


@pytest.fixture
def cloud(monkeypatch):
    calls = []
    monkeypatch.setattr(pii, "mask_for_cloud", fake_mask, raising=False)
    monkeypatch.setattr(pii, "unmask", lambda v, m: re.sub(r"\[W\d+\]", lambda x: m.get(x.group(0), x.group(0)), v),
                        raising=False)
    monkeypatch.setattr(llm, "cloud_available", lambda tier="fast": True)
    monkeypatch.setattr(llm, "local_available", lambda: False)
    answers = {"fast": dict(ANSWER), "strong": dict(ANSWER)}

    def cloud_json(tier, system, user_text, schema, max_tokens=1200, known_pii=None):
        assert known_pii is not None
        calls.append((tier, user_text))
        # Copy placeholders the way a model does: the line descriptions as they appear in the text.
        out = dict(answers[tier])
        rev = {v: k for k, v in LAST_MAPPING.items()}
        descs = [f"{rev.get('Steel')} {rev.get('sheet')} 2mm", f"{rev.get('Pallet')} {rev.get('transport')}"]
        if None not in rev.values():
            out["lines"] = [dict(out["lines"][0], description=descs[0]), dict(out["lines"][1], description=descs[1])]
        return out
    monkeypatch.setattr(llm, "cloud_json", cloud_json)
    return calls, answers


def _run(em, docs, **kw):
    t1 = facts.extract_facts(em, docs, ["PN01009"], "FR")
    return t1, llm_extract.extract(em, docs, t1, {"x"}, known_po_refs=["PN01009"], country="FR", **kw)


def test_no_model_call_when_tier1_validated(cloud):
    em, docs = doc_email(ODD.replace("Steel sheet 2mm\n7\n48.5\n339,50\nPallet transport\n7\n185.0\n1 295,00",
                                     "Steel sheet 2mm ; 7 ; 48.5 ; 339,50\nPallet transport ; 7 ; 185.0 ; 1 295,00"))
    t1, out = _run(em, docs)
    assert t1.validated and out is t1 and cloud[0] == []


def test_cascade_validates_and_unmasks(cloud):
    em, docs = doc_email(ODD, hidden="SECRET HIDDEN", metadata={"Author": "Jean Secret"},
                         body="Bonjour Jean, ci-joint. Jean Martin +33 6 11 22 33 44")
    t1, out = _run(em, docs)
    assert not t1.validated
    assert out.validated and out.tier == "haiku" and out.confidence >= 0.8
    assert [l.description for l in out.lines] == ["Steel sheet 2mm", "Pallet transport"]
    sent = cloud[0][0][1]
    for forbidden in ("SECRET", "Jean", "+33", "Facture", "Aciers"):  # hidden, metadata, body, subject, names
        assert forbidden not in sent
    assert "[W" in sent and "1 961,40" in sent


def test_disagreement_escalates_and_never_trusts_a_single_disputed_model(cloud):
    calls, answers = cloud
    answers["fast"] = dict(ANSWER, total="9 999,00")
    answers["strong"] = dict(ANSWER, total="9 999,00")
    em, docs = doc_email(ODD)
    _t1, out = _run(em, docs)
    assert [c[0] for c in calls] == ["fast", "strong"]
    assert not out.validated and out.confidence < 0.8


def test_no_cloud_without_masking_interface(monkeypatch, cloud):
    monkeypatch.delattr(pii, "mask_for_cloud")
    em, docs = doc_email(ODD)
    t1, out = _run(em, docs)
    assert cloud[0] == [] and out is t1


def test_body_invoice_sends_only_the_invoice_part(cloud):
    em, docs = body_email("Bonjour Jean Martin,\nvoici la facture.\n---\n" + ODD + "\n")
    _run(em, docs)
    assert "Jean" not in cloud[0][0][1] and "Bonjour" not in cloud[0][0][1]


def test_deadline_stops_model_calls(cloud):
    em, docs = doc_email(ODD)
    _t1, out = _run(em, docs, deadline=0.0)
    assert cloud[0] == [] and not out.validated


def test_local_model_when_no_cloud(monkeypatch):
    monkeypatch.setattr(llm, "cloud_available", lambda tier="fast": False)
    monkeypatch.setattr(llm, "local_available", lambda: True)
    plain = dict(ANSWER, lines=[dict(ANSWER["lines"][0], description="Steel sheet 2mm"),
                                dict(ANSWER["lines"][1], description="Pallet transport")])
    monkeypatch.setattr(llm, "local_json", lambda *a, **k: plain)
    em, docs = doc_email(ODD)
    _t1, out = _run(em, docs)
    assert out.validated and out.tier == "local"
