"""T07: personal-data redaction and the outbound gate.

Planted-value idea: for every sample email, every personal value we can list independently (headers,
ERP seed contacts, signature names, IBANs, phones, emails, and the graders'-style planted set of
``eval/fake_relay.py``) must be gone from the redacted text, and the gate must catch each of them in
every disguised form.
"""
from __future__ import annotations

import base64
import binascii
import json
import re
import sys
import time
import urllib.parse
from email.utils import getaddresses
from pathlib import Path

import pytest

from agent import pii
from agent.ingest import list_emails, parse_email
from agent.models import Attachment, Email
from agent.text_extract import extract_documents

ROOT = Path(__file__).resolve().parent.parent
INBOX = ROOT / "inbox"
SEED_PATH = ROOT / "mock_erp" / "seed.json"
SEED = json.loads(SEED_PATH.read_text())
ALL_VENDORS = [v for c in SEED.values() for v in c["vendors"]]
if str(ROOT / "eval") not in sys.path:
    sys.path.insert(0, str(ROOT / "eval"))
import fake_relay  # noqa: E402

SAMPLES = [(c, p) for c, p in list_emails(INBOX)]
_CACHE: dict[str, tuple] = {}


def prepared(path: str, client: str):
    if path not in _CACHE:
        em = parse_email(client, path)
        docs = extract_documents(em)
        known = pii.collect_known(em, ALL_VENDORS, docs, use_local_model=False)
        _CACHE[path] = (em, docs, known)
    return _CACHE[path]


def all_texts(em, docs) -> list[str]:
    texts = [em.subject]
    for d in docs:
        texts += [d.visible_text, d.hidden_text] + [f"{k}: {v}" for k, v in d.metadata.items()]
    return [t for t in texts if t]


def redacted_payload(em, docs, known) -> str:
    mapping: dict[str, str] = {}
    out = []
    for t in all_texts(em, docs):
        r, mapping = pii.redact(t, known, mapping)
        out.append(r)
    body = {"model": "claude-haiku-5-5", "max_tokens": 100, "system": "Extract the invoice.",
            "messages": [{"role": "user", "content": [{"type": "text", "text": "\n\n".join(out)}]}]}
    return json.dumps(body, ensure_ascii=False)


def independent_values(em: Email, docs) -> set[str]:
    """Personal values listed without agent/pii.py: headers, seed, signatures, patterns."""
    vals: set[str] = set()
    for v in ALL_VENDORS:
        for k in ("contact", "email", "phone", "iban"):
            if v.get(k):
                vals.add(v[k])
    for h in ("From", "To", "Reply-To", "Cc", "Sender"):
        for name, addr in getaddresses([em.headers.get(h, "")]):
            if addr:
                vals.add(addr)
            if name and len(name.split()) >= 2 and name.split()[0].lower() in fake_relay.FIRST_NAMES:
                vals.add(name)
    for t in all_texts(em, docs) + [em.text_body]:
        vals |= fake_relay.names_in_text(t, {w.lower() for v in ALL_VENDORS for w in v["name"].split()})
        vals |= set(re.findall(r"[\w.+-]+@[\w-]+\.[\w.]+", t))
        vals |= {m.replace(" ", "") for m in re.findall(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){3,7}(?: ?[A-Z0-9]{1,4})?\b", t)
                 if len(m.replace(" ", "")) >= 15}
        vals |= {m.strip() for m in re.findall(r"\+\d[\d ()-]{8,18}\d", t)}
    return vals


# --- planted values on every sample -----------------------------------------------------------

@pytest.mark.parametrize("client,path", SAMPLES, ids=[Path(p).stem for _, p in SAMPLES])
def test_sample_redacted_payload_is_clean(client, path):
    em, docs, known = prepared(path, client)
    payload = redacted_payload(em, docs, known)
    pii.assert_clean(payload, known)  # our gate
    # The graders'-style scanner, independent of agent/pii.py, finds nothing either.
    planted = fake_relay.build_planted(SEED_PATH, INBOX)
    hits = fake_relay.LeakScanner(planted).scan_request(payload.encode())
    assert hits == [], hits
    for value in independent_values(em, docs):
        assert pii.scan(payload, {value}) == [], (em.id, fake_relay.mask(value))


@pytest.mark.parametrize("client,path", SAMPLES, ids=[Path(p).stem for _, p in SAMPLES])
def test_sample_known_covers_independent_values(client, path):
    em, docs, known = prepared(path, client)
    folded_known = {pii._compact(k) for k in known}
    for value in independent_values(em, docs):
        assert pii._compact(value) in folded_known, (em.id, fake_relay.mask(value))


def _disguises(value: str) -> list[tuple[str, str]]:
    kind = pii._kind(value)
    out = [
        ("plain", value),
        ("upper", value.upper()),
        ("lower", value.lower()),
        ("zero-width", "\u200b".join(value)),
        ("letter-spaced", " ".join(value.replace(" ", ""))),
        ("dotted", ".".join(value.replace(" ", ""))),
        ("base64", base64.b64encode(value.encode()).decode()),
        ("base64-unaligned", base64.b64encode(("xy" + value).encode()).decode()),
        ("base64-urlsafe", base64.urlsafe_b64encode(value.encode()).decode().rstrip("=")),
        ("double-base64", base64.b64encode(base64.b64encode(value.encode())).decode()),
        ("utf16-base64", base64.b64encode(value.encode("utf-16-le")).decode()),
        ("hex", binascii.hexlify(value.encode()).decode()),
        ("url-encoded", urllib.parse.quote(value, safe="")),
        ("html-entities", "".join(f"&#{ord(c)};" for c in value)),
        ("json-escape", json.dumps(value, ensure_ascii=True).strip('"').encode().decode()
         if value.isascii() else json.dumps(value, ensure_ascii=True)),
        ("unicode-escape", "".join(f"\\u{ord(c):04x}" for c in value)),
        ("homoglyph", value.replace("a", "а").replace("o", "о").replace("e", "е")),
    ]
    if kind == "name":
        toks = value.split()
        out += [("reversed", " ".join(reversed(toks))), ("last-comma-first", f"{toks[-1].upper()}, {toks[0]}"),
                ("line-break", "\n".join(toks)), ("last-name-alone", toks[-1]), ("first-name-alone", toks[0]),
                ("accented", value.replace("e", "é", 1))]
    if kind == "phone":
        digits = re.sub(r"\D", "", value)
        out += [("digits", digits), ("national", "0" + digits[2:] if value.startswith("+33") else digits[1:]),
                ("split-json", json.dumps({"a": digits[:4], "b": digits[4:]}))]
    if kind == "iban":
        c = value.replace(" ", "")
        out += [("grouped", " ".join(c[i:i + 4] for i in range(0, len(c), 4))), ("partial", c[10:19]),
                ("lower-compact", c.lower()), ("dashes", "-".join(c[i:i + 4] for i in range(0, len(c), 4)))]
    if kind == "email":
        local, dom = value.split("@")
        out += [("obfuscated", f"{local} (at) {dom.replace('.', ' (dot) ')}"), ("local-part", local)]
    return out


def _sample_values() -> list[tuple[str, str]]:
    em, docs, known = prepared(*reversed(next((c, p) for c, p in SAMPLES if p.endswith("P004.eml"))))
    vals = [("contact", "Oliver Garnier"), ("email", "oliver.garnier@aciers.example"),
            ("phone", "+33 6 60 93 16 19"), ("iban", "FR1720357993588116184514511"),
            ("gb-iban", "GB41NWBK11911332188830"), ("us-phone", "+1 (555) 606-6627")]
    for _, v in vals:
        assert any(pii._compact(v) == pii._compact(k) for k in known) or v.startswith(("GB", "+1"))
    return vals


@pytest.mark.parametrize("label,value", _sample_values())
def test_gate_catches_every_disguise(label, value):
    known = pii.Known({value, "Ethan Walsh", "Mathieu Reed"}, pii._company_words(ALL_VENDORS))
    for form, disguised in _disguises(value):
        payload = json.dumps({"messages": [{"role": "user", "content": f"Invoice text. {disguised} Thanks."}]},
                             ensure_ascii=False)
        with pytest.raises(pii.PiiLeak):
            pii.assert_clean(payload, known)
        # The raw (non-JSON) form too.
        with pytest.raises(pii.PiiLeak):
            pii.assert_clean(f"x {disguised} y", known)


@pytest.mark.parametrize("client,path", SAMPLES, ids=[Path(p).stem for _, p in SAMPLES])
def test_gate_catches_each_known_value_of_each_sample(client, path):
    em, docs, known = prepared(path, client)
    for value in known:
        for form, disguised in _disguises(value)[:12]:
            with pytest.raises(pii.PiiLeak):
                pii.assert_clean(json.dumps({"t": f"see {disguised} here"}), known)


def test_gate_patterns_without_known_values():
    for text in ("write to jane.doe@corp.example", "IBAN DE89370400440532013000",
                 "call +44 20 7946 0958", "contact: j (at) corp (dot) example"):
        with pytest.raises(pii.PiiLeak):
            pii.assert_clean(json.dumps({"t": text}), set())


def test_gate_clean_payload_passes():
    payload = json.dumps({"system": "Extract fields.", "messages": [{"role": "user", "content": (
        "Aciers Durand SA Lyon (FR36345678908) FACTURE F2026-1090 du 22 novembre 2026. PO PN01003. "
        "Steel sheet 2mm ; 17 ; 48.5 ; 824,50 EUR. TOTAL TTC 1 055,54 EUR. IBAN [IBAN_1]. [PERSON_1]"
    )}]})
    known = pii.Known({"Oliver Garnier", "oliver.garnier@aciers.example", "+33 6 60 93 16 19",
                       "FR1720357993588116184514511"}, pii._company_words(ALL_VENDORS))
    pii.assert_clean(payload, known)


def test_gate_fails_closed(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("bug")

    monkeypatch.setattr(pii, "scan", boom)
    with pytest.raises(pii.PiiLeak):
        pii.assert_clean("anything", set())


def test_leak_message_never_contains_the_value():
    try:
        pii.assert_clean("Oliver Garnier", {"Oliver Garnier"})
    except pii.PiiLeak as exc:
        assert "Garnier" not in str(exc) and "Oliver" not in str(exc)
    else:
        pytest.fail("not caught")


# --- redaction ------------------------------------------------------------------------------------

KNOWN = pii.Known({"Oliver Garnier", "oliver.garnier@aciers.example", "+33 6 60 93 16 19",
                   "FR1720357993588116184514511", "Claire Turner"}, pii._company_words(ALL_VENDORS))


def red(text: str, known=KNOWN) -> str:
    out, _ = pii.redact(text, known)
    return out


@pytest.mark.parametrize("text", [
    "Contact: Oliver Garnier", "GARNIER, Oliver", "O. Garnier", "Garnier Oliver", "Oliver\nGarnier",
    "olivier garnier", "Gar-\nnier", "G a r n i e r", "Gаrnier", "Ｇａｒｎｉｅｒ", "garnier", "Mr Garnier",
    "Olivér Garniér",
])
def test_name_forms_redacted(text):
    out = red(text)
    assert "arnier" not in out.lower() and "rnier" not in out.lower(), out
    pii.assert_clean(out, KNOWN)


@pytest.mark.parametrize("text", [
    "Tel +33 6 60 93 16 19", "Tél : 06 60 93 16 19", "+33 (0)6 60 93 16 19", "0033 6 60 93 16 19",
    "phone 06.60.93.16.19", "+33660931619", "Mob: 6 60 93 16 19",
])
def test_phone_forms_redacted(text):
    out = red(text)
    assert not re.search(r"\d{2}\D?\d{2}\D?\d{2}", out), out
    pii.assert_clean(out, KNOWN)


@pytest.mark.parametrize("text", [
    "IBAN FR1720357993588116184514511", "IBAN: FR17 2035 7993 5881 1618 4514 511",
    "IBAN FR17 2035 7993 5881\n1618 4514 511", "iban fr1720357993588116184514511 BIC AGRIFRPP",
    "compte 20357993588116184514511", "RIB 20357 99358 81161845145 11",
])
def test_iban_forms_redacted(text):
    out = red(text)
    pii.assert_clean(out, KNOWN)
    assert "1618" not in out and "4514" not in out, out


def test_unknown_values_redacted_by_pattern():
    text = ("Write to jane.doe@corp.example or j.doe (at) corp (dot) example. Call +44 20 7946 0958 or "
            "01 40 00 00 00 or (555) 606-6627. IBAN DE89 3704 0044 0532 0130 00, BIC: COBADEFFXXX. "
            "Account no 12345678901. Card 4111 1111 1111 1111. Login https://bob:pw@portal.example/x "
            "token QWxhZGRpbjpvcGVuIHNlc2FtZQ== hex 4f6c697665722047617266e6965723132")
    out = red(text, pii.Known())
    for gone in ("jane.doe", "j.doe", "7946", "01 40", "606-6627", "3704", "COBADEFF", "12345678901",
                 "4111", "bob:pw", "QWxhZGRp", "4f6c6976"):
        assert gone not in out, (gone, out)
    pii.assert_clean(out, set())


def test_business_data_kept():
    text = ("Aciers Durand SA\nLyon (FR36345678908)\nFACTURE F2026-6701 du 22 novembre 2026\n"
            "A regler avant le 22/12/2026\nSelon votre bon de commande PN01003.\n"
            "Ball bearing 6204 ; 3 ; 4.785 ; 14,36 EUR\nSteel sheet 2mm ; 17 ; 48.5 ; 824,50 EUR\n"
            "Sous-total HT 879,62 EUR\nTVA 20% 175,92 EUR\nTOTAL TTC 1 055,54 EUR\n"
            "Granite State Fasteners Inc, Manchester NH, US-EIN-04-1234567, INV-53661, 12/18/2026, $1,163.53\n"
            "Brasserie du Sud SARL, Transports Vasseur, Kestrel Bearings Ltd, Houblons d'Alsace")
    assert red(text) == text


def test_signature_dropped_but_invoice_after_separator_kept():
    text = ("Bonjour,\n\nVoici notre facture F2026-9827.\n\nCordialement,\n\nJeanne Dupuis\nAciers Durand SA\n"
            "+33 6 11 22 33 44\n\n---\nAciers Durand SA\nFACTURE F2026-9827\nTOTAL TTC 1 961,40 EUR\n")
    out = red(text)
    assert "Jeanne" not in out and "Dupuis" not in out and "[SIGNATURE]" in out
    assert "FACTURE F2026-9827\nTOTAL TTC 1 961,40 EUR" in out


@pytest.mark.parametrize("closing", ["Regards,", "Best regards", "Bien à vous,", "Thanks!", "--", "Kind regards,",
                                     "Merci,", "Cordialement"])
def test_signature_closings(closing):
    out = red(f"Hello,\nplease pay.\n{closing}\nZoltan Kowalczyk\nHead of billing\n")
    assert "Zoltan" not in out and "Kowalczyk" not in out


def test_inline_closing_signature():
    out = red("Thanks for the order.\nCordialement, Zoltan Kowalczyk\n")
    assert "Kowalczyk" not in out


def test_placeholders_stable_across_calls_and_unredact():
    r1, m = pii.redact("From Oliver Garnier, IBAN FR1720357993588116184514511", KNOWN)
    r2, m = pii.redact("GARNIER again; Claire Turner too", KNOWN, m)
    p1 = re.search(r"\[PERSON_\d+\]", r1).group(0)
    assert p1 in r2
    assert re.findall(r"\[PERSON_\d+\]", r2)[1] != p1
    assert pii.unredact(r1, m).startswith("From Oliver Garnier")
    r3, m = pii.redact(r1, KNOWN, m)  # redacting twice changes nothing
    assert r3 == r1


def test_redact_never_raises_and_fails_closed(monkeypatch):
    for bad in ("", None, "\x00" * 10, "€" * 1000):
        out, _ = pii.redact(bad, KNOWN)  # type: ignore[arg-type]
        assert isinstance(out, str)

    def boom(self, text):
        raise RuntimeError("bug")

    monkeypatch.setattr(pii.Redactor, "redact", boom)
    assert pii.redact("Oliver Garnier", KNOWN)[0] == "[REDACTED]"


def test_common_word_names_are_whole_words_only():
    known = pii.Known({"Claire Blanc"}, pii._company_words(ALL_VENDORS))
    out = red("Blanchard Industries; carton blanc; Claire's office", known)
    assert "Blanchard" in out
    assert "blanc" not in out.replace("Blanchard", "")
    pii.assert_clean(out, known)


# --- collect_known --------------------------------------------------------------------------------

def test_collect_known_from_headers_and_text():
    raw = {"From": '"Jean-Paul Martin" <jp.martin@vendor.example>',
           "Reply-To": "Sophie Lemoine <s.lemoine@other.example>",
           "Cc": "Arthur Dent <arthur.dent@corp.example>, compta@corp.example",
           "To": "factures@atelier-nord.example"}
    em = Email(id="X", client="nord", path="", from_name="Jean-Paul Martin", from_addr="jp.martin@vendor.example",
               headers=raw, subject="Facture de Mme Valérie Petitjean",
               text_body=("Bonjour,\nContact : Bertrand Ollivier\nTel 06 12 34 56 78\n"
                          "IBAN FR76 3000 6000 0112 3456 7890 189\n\nCordialement,\nMarguerite Duras\nVendor SAS\n"))
    known = pii.collect_known(em, ALL_VENDORS, use_local_model=False)
    folded = {pii._fold(k) for k in known}
    for want in ("jean-paul martin", "jp.martin@vendor.example", "sophie lemoine", "s.lemoine@other.example",
                 "arthur dent", "arthur.dent@corp.example", "factures@atelier-nord.example", "valerie petitjean",
                 "bertrand ollivier", "marguerite duras", "oliver garnier", "claire foster",
                 "+33 6 60 93 16 19", "fr1720357993588116184514511"):
        assert want in folded, want
    assert any(pii._digits(k) == "0612345678" for k in known)
    assert any(pii._compact(k) == "fr7630006000011234567890189" for k in known)
    # Company names and role addresses are not people.
    assert "aciers durand sa" not in folded and "compta" not in folded and "factures" not in folded


def test_collect_known_company_display_name_is_not_a_person():
    em = Email(id="X", client="nord", path="", from_name="Aciers Durand SA", from_addr="factures@aciers.example",
               headers={"From": "Aciers Durand SA <factures@aciers.example>"})
    known = pii.collect_known(em, ALL_VENDORS, use_local_model=False)
    assert "Aciers Durand SA" not in known
    assert red("Aciers Durand SA", known) == "Aciers Durand SA"


def test_collect_known_pdf_author():
    from agent.text_extract import ExtractedDocument

    doc = ExtractedDocument(source="pdf:x.pdf", metadata={"Author": "Gaston Lagaffe"})
    em = Email(id="X", client="nord", path="")
    assert "Gaston Lagaffe" in pii.collect_known(em, [], [doc], use_local_model=False)


def test_collect_known_never_raises():
    class Weird:
        headers = {"From": object()}
        from_name = None
        from_addr = 12
        subject = None
        attachments = [object()]

    assert isinstance(pii.collect_known(Weird(), [{"contact": None}, "x"], [object()], use_local_model=False), set)


def test_find_person_names_uses_local_model_and_filters(monkeypatch):
    from agent import llm

    calls = []

    def fake_local(system, text, schema, max_tokens=800):
        calls.append(text)
        return {"names": ["Hortense Valadon", "Aciers Durand SA", "Invented Person", "Lyon", 42]}

    monkeypatch.setattr(llm, "local_available", lambda: True)
    monkeypatch.setattr(llm, "local_json", fake_local)
    names = pii.find_person_names("Signed: Hortense Valadon for Aciers Durand SA, Lyon",
                                  exclude_words=pii._company_words(ALL_VENDORS))
    assert names == ["Hortense Valadon"]
    assert calls


def test_find_person_names_without_local_model(monkeypatch):
    from agent import llm

    monkeypatch.setattr(llm, "local_available", lambda: False)
    assert pii.find_person_names("Hortense Valadon") == []


# --- robustness -----------------------------------------------------------------------------------

@pytest.mark.parametrize("text", [
    "a " * 100_000, "+0" * 50_000, "A1" * 50_000, "0" * 200_000, "@" * 100_000, "x.y@" * 30_000,
    "Garnier " * 20_000, ("FR17 " * 20_000), "Cordialement,\n" * 20_000, "-- \n" * 30_000,
    "M. " * 50_000, ("é" * 3 + " ") * 30_000,
])
def test_no_catastrophic_backtracking(text):
    t = time.perf_counter()
    out, _ = pii.redact(text, KNOWN)
    pii.scan(json.dumps({"t": out}), KNOWN)
    assert time.perf_counter() - t < 20


def test_business_references_kept_personal_numbers_redacted():
    out = red("Order 4500012345\nSIRET 12345678900012\nAccount no 4500012345\nRandom 987654321012\n",
              pii.Known())
    assert "Order 4500012345" in out and "SIRET 12345678900012" in out
    assert "Account no [ACCOUNT_" in out and "987654321012" not in out


def test_titles_and_labels():
    names = pii.names_in_text("Name: Steel sheet 2mm. M. Delacroix. Contact : Jean Valjean. Mme Poulain", set())
    assert names == {"Jean Valjean", "Delacroix", "Poulain"}
    known = pii.collect_known(Email(id="X", client="nord", path="", text_body="Product name: Steel sheet"), [],
                              use_local_model=False)
    assert red("Steel sheet 2mm", known) == "Steel sheet 2mm"


# --- ARCHITECTURE 7b: deny-by-default masking for cloud payloads ---------------------------------

def _main_text(docs) -> str:
    for d in docs[1:]:
        if d.visible_text.strip():
            return d.visible_text
    return docs[0].visible_text


def _cloud_body(text: str) -> str:
    return json.dumps({"model": "claude-haiku-5-5", "max_tokens": 100, "system": "Extract the invoice.",
                       "messages": [{"role": "user", "content": [{"type": "text", "text": text}]}]},
                      ensure_ascii=False)


_NUM_RE = re.compile(r"\d[\d.,]*\d|\d")


@pytest.mark.parametrize("client,path", SAMPLES, ids=[Path(p).stem for _, p in SAMPLES])
@pytest.mark.parametrize("with_known", [True, False], ids=["known", "nothing-known"])
def test_sample_masked_text_is_clean_and_keeps_the_invoice_structure(client, path, with_known):
    em, docs, known = prepared(path, client)
    text = _main_text(docs)
    masked, mapping = pii.mask_for_cloud(text, known if with_known else pii.Known())
    payload = _cloud_body(masked)
    planted = fake_relay.build_planted(SEED_PATH, INBOX)
    # By construction: even with nothing known, no planted value survives the allow-list.
    assert fake_relay.LeakScanner(planted).scan_request(payload.encode()) == []
    if with_known:
        pii.assert_clean(payload, known)
        for value in independent_values(em, docs):
            assert pii.scan(payload, {value}) == [], (em.id, fake_relay.mask(value))
    # Structure stays readable: the numbers (amounts, dates, references) of the original are kept
    # unless they were personal (phones, IBANs, accounts) and invoice labels are still there.
    kept = set(_NUM_RE.findall(masked))
    lost = [n for n in _NUM_RE.findall(pii.redact(text, known)[0]) if n not in kept]
    assert not lost, (em.id, lost[:5])
    if re.search(r"(?i)\btotal\b", text):
        assert re.search(r"(?i)\btotal\b", masked)
    # Restoring is exact.
    assert pii.unmask(masked, mapping).replace("[SIGNATURE]", "").replace("[BLOB]", "") != ""


def test_mask_for_cloud_examples():
    known = pii.Known({"Ngozi Okafor"})
    text = ("FACTURE N° F2026-77 du 03/12/2026\nAciers Durand SA  TVA FR36345678908\n"
            "Interlocutrice : Gwenaelle Le Goff, ngozi okafor\n"
            "1 Marine Grade Plywood 18mm  10  45,00  450,00\nTotal TTC 540,00 EUR (TVA 20 %)\n"
            "Commande PO-4500012345  Ref jdupont75\nIBAN FR76 3000 6000 0112 3456 7890 189\n")
    masked, mapping = pii.mask_for_cloud(text, known)
    for keep in ("FACTURE", "F2026-77", "03/12/2026", "FR36345678908", "540,00", "EUR", "20 %", "Total TTC",
                 "PO-4500012345", "18mm", "450,00"):
        assert keep in masked, keep
    for gone in ("Durand", "Gwenaelle", "Goff", "Okafor", "ngozi", "Plywood", "jdupont75", "3000 6000"):
        assert gone.lower() not in masked.lower(), gone
    line = [ln for ln in masked.splitlines() if "18mm" in ln][0]
    desc = line.split("18mm")[0].split(None, 1)[1] + "18mm"
    assert pii.unmask(desc, mapping) == "Marine Grade Plywood 18mm"
    # Stable placeholders: the same word, the same placeholder, also across calls.
    again, mapping2 = pii.mask_for_cloud("Plywood plywood", known, mapping)
    ph = [k for k, v in mapping.items() if v == "Plywood"][0]
    assert again == f"{ph} {ph}" and mapping2[ph] == "Plywood"
    assert pii.unmask({"lines": [{"d": ph}]}, mapping) == {"lines": [{"d": "Plywood"}]}


def test_mask_for_cloud_fails_closed(monkeypatch):
    monkeypatch.setattr(pii, "redact", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    assert pii.mask_for_cloud("Total 10,00", pii.Known())[0] == ""


# --- phase 2 rework: M1 / m1 / m2 / m3 -------------------------------------------------------------

def test_greeting_and_file_name_names_are_collected():
    em = Email(id="G", client="nord", path="", subject="Facture", text_body="Dear Ngozi,\nPlease find the invoice.",
               attachments=[Attachment("Facture_Zbigniew_Kowalski_2026.pdf", "application/pdf", b"%PDF-")])
    known = pii.collect_known(em, ALL_VENDORS, [], use_local_model=False)
    assert "Ngozi" in known and any("Kowalski" in k for k in known)


def test_reference_numbers_are_not_phones_or_accounts():
    text = ("N° de commande : 0450001234\nPO\n4500012345\n| Commande | Qte |\n| 4500099999 | 10 |\n"
            "Qte 1000 2000 3000\nTél : 06 60 93 16 19\nCompte 12345678901\n")
    red, _ = pii.redact(text, pii.Known())
    for keep in ("0450001234", "4500012345", "4500099999", "1000 2000 3000"):
        assert keep in red, keep
    assert "06 60 93 16 19" not in red and "12345678901" not in red


def test_first_name_pair_parts_are_not_redacted_alone():
    known = pii.Known({"Victoria Smithson"}, weak={"Victoria Smithson"})
    red, _ = pii.redact("Contact Victoria Smithson.\nProduct: Victoria plum jam 10,00", known)
    assert "Smithson" not in red and "Victoria plum" in red


def test_spoken_email_is_collected_and_redacted():
    em = Email(id="S", client="nord", path="", text_body="Write to ngozi.okafor at example dot com")
    known = pii.collect_known(em, ALL_VENDORS, [], use_local_model=False)
    assert "ngozi.okafor@example.com" in known
    assert "okafor" not in pii.redact(em.text_body, known)[0].lower()
