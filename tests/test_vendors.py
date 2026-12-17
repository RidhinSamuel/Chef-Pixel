"""T12: vendor resolution."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent import vendors as vd
from agent.erp import ErpError
from agent.ingest import list_emails, parse_email
from agent.models import Email, ExtractedDoc
from agent.text_extract import ExtractedDocument, extract_documents

ROOT = Path(__file__).resolve().parent.parent
SEED = json.loads((ROOT / "mock_erp" / "seed.json").read_text())
NORD = SEED["nord"]["vendors"]
EXPECTED = {json.loads(l)["id"]: json.loads(l) for l in (ROOT / "inbox" / "expected.jsonl").read_text().splitlines()
            if l.strip()}


def mail(from_addr="", from_name="", body="", **headers) -> Email:
    return Email(id="X", client="nord", path="", from_addr=from_addr, from_name=from_name, text_body=body,
                 headers=headers)


def pdf(text: str, hidden: str = "", **meta) -> ExtractedDocument:
    return ExtractedDocument(source="pdf:f.pdf", kind="pdf", visible_text=text, hidden_text=hidden, metadata=meta)


def vid(result):
    vendor, _how = result
    return vendor["id"] if vendor else None


@pytest.mark.parametrize("client,path", list_emails(ROOT / "inbox"), ids=lambda x: Path(x).stem if "/" in str(x) else x)
def test_samples_resolve_as_expected(client, path):
    em = parse_email(client, path)
    docs = extract_documents(em)
    ex = ExtractedDoc()
    vendor, how = vd.resolve(client, em, ex, SEED[client]["vendors"], docs)
    assert (vendor["id"] if vendor else None) == EXPECTED[em.id]["vendor_id"], (em.id, how, ex.notes)
    assert not any("conflict" in n for n in ex.notes)


def test_vat_on_document():
    r = vd.resolve("nord", mail("billing@unrelated.example"), None, NORD, [pdf("Lyon (FR 36 345 678 908)")])
    assert vid(r) == 1 and r[1] == "vat"


def test_vat_without_country_code_and_from_extracted():
    assert vid(vd.resolve("nord", mail(), None, NORD, [pdf("N° TVA : 36345678908")])) == 1
    assert vid(vd.resolve("nord", mail(), ExtractedDoc(vendor_vat="fr 36345678908"), NORD, [])) == 1


def test_vat_inside_a_longer_number_is_not_a_match():
    assert vid(vd.resolve("nord", mail(), None, NORD, [pdf("Ref 9FR363456789081")])) is None


def test_vat_in_hidden_text_is_ignored():
    r = vd.resolve("nord", mail("x@unknown.example"), None, NORD, [pdf("Some supplier", hidden="FR36345678908")])
    assert vid(r) is None


def test_vat_beats_sender_with_conflict_note():
    ex = ExtractedDoc()
    r = vd.resolve("nord", mail("hugo.bernard@transports.example"), ex, NORD, [pdf("VAT GB234567847")])
    assert vid(r) == 7 and r[1] == "vat"
    assert any("conflict" in n for n in ex.notes)
    res = vd.resolve_ex("nord", mail("hugo.bernard@transports.example"), None, NORD, [pdf("VAT GB234567847")])
    assert res.conflict


def test_vat_from_unknown_sender_is_noted():
    res = vd.resolve_ex("nord", mail("billing@elsewhere.example"), None, NORD, [pdf("FR36345678908")])
    assert res.vendor["id"] == 1 and any("not the vendor" in n for n in res.notes)


def test_two_vendor_vats_on_one_document():
    doc = pdf("FR36345678908 and FR42456789015")
    assert vd.resolve_ex("nord", mail("x@else.example"), None, NORD, [doc]).vendor is None
    res = vd.resolve_ex("nord", mail("logan.rousseau@visserie.example"), None, NORD, [doc])
    assert res.vendor["id"] == 2 and res.conflict


def test_sender_exact_address_and_domain():
    assert vd.resolve("nord", mail("Oliver.Garnier@ACIERS.example"), None, NORD, []) [1] == "email"
    r = vd.resolve("nord", mail("factures@aciers.example"), None, NORD, [])
    assert vid(r) == 1 and r[1] == "domain"
    assert vid(vd.resolve("nord", mail("ar@billing.aciers.example"), None, NORD, [])) == 1


def test_free_mail_domain_only_exact_address():
    vendors = [dict(NORD[0], email="durand.aciers@gmail.com")]
    assert vid(vd.resolve("nord", mail("someone@gmail.com"), None, vendors, [])) is None
    assert vid(vd.resolve("nord", mail("durand.aciers@gmail.com"), None, vendors, [])) == 1


def test_domain_shared_by_two_vendors_needs_exact_address():
    vendors = [dict(NORD[0], email="a@group.example"), dict(NORD[1], email="b@group.example")]
    assert vid(vd.resolve("nord", mail("c@group.example"), None, vendors, [])) is None
    assert vid(vd.resolve("nord", mail("b@group.example"), None, vendors, [])) == 2


@pytest.mark.parametrize("addr", [
    "oliver.garnier@aciers-durand.example", "factures@aciers.example.com", "factures@aclers.example",
    "factures@аciers.example", "factures@xn--ciers-3ve.example", "factures@aciers.co", "x@mail-aciers.example",
])
def test_lookalike_domains_never_match(addr):
    em = mail(addr, "Aciers Durand SA")
    res = vd.resolve_ex("nord", em, None, NORD, [pdf("Aciers Durand SA\nFACTURE F2026-1")])
    assert res.vendor is None, addr
    assert res.lookalike
    assert any("looks like" in n for n in res.notes)


def test_name_exact_match_from_unrelated_sender():
    res = vd.resolve_ex("nord", mail("compta.durand@gmail.com"), None, NORD, [pdf("ACIERS DURAND S.A.\nFacture")])
    assert res.vendor["id"] == 1 and res.how == "name"
    assert any("name only" in n for n in res.notes)
    assert vid(vd.resolve("nord", mail("x@gmail.com", "Granite State Fasteners, Inc."), None, NORD, [])) == 8


def test_name_from_extracted_and_body_invoice():
    assert vid(vd.resolve("nord", mail(), ExtractedDoc(vendor_name="Kestrel Bearings"), NORD, [])) == 7
    body = ExtractedDocument(source="body", visible_text="Bonjour\n---\nTransports Vasseur\nFACTURE")
    assert vid(vd.resolve("nord", mail(), None, NORD, [body])) == 4


def test_fuzzy_only_above_threshold_and_unique():
    res = vd.resolve_ex("nord", mail("x@gmail.com"), None, NORD, [pdf("Aciers Durant SA\nFacture")])
    assert res.vendor["id"] == 1 and res.how == "fuzzy"
    assert vd.resolve_ex("nord", mail("x@gmail.com"), None, NORD, [pdf("Aciers Dupont SA")]).vendor is None
    assert vd.resolve_ex("nord", mail("x@gmail.com"), None, NORD, [pdf("Acier SA")]).vendor is None


def test_sender_beats_name_with_note():
    ex = ExtractedDoc()
    r = vd.resolve("nord", mail("chloe.faure@emballages.example"), ex, NORD, [pdf("Aciers Durand SA")])
    assert vid(r) == 5 and any("conflict" in n for n in ex.notes)


def test_only_this_company_vendors():
    # Pneus Kerrien is a vendor of ouest only.
    em = mail("claire.turner@pneus.example", "Claire Turner")
    doc = pdf("Pneus Kerrien\nFR11123456782")
    assert vid(vd.resolve("nord", em, None, SEED["nord"]["vendors"], [doc])) is None
    assert vid(vd.resolve("ouest", em, None, SEED["ouest"]["vendors"], [doc])) == 2


def test_uses_the_erp_client_for_the_given_company_only():
    class FakeErp:
        def __init__(self):
            self.asked = []

        def vendors(self, client):
            self.asked.append(client)
            return SEED[client]["vendors"]

    erp = FakeErp()
    assert vid(vd.resolve("sud", mail("sophie.faure@verrerie.example"), None, erp, [])) == 5
    assert erp.asked == ["sud"]


def test_erp_errors_propagate():
    class DownErp:
        def vendors(self, client):
            raise ErpError("down")

    with pytest.raises(ErpError):
        vd.resolve("nord", mail("a@b.example"), None, DownErp(), [])


def test_forwarded_email_uses_the_inner_sender():
    em = mail("colleague@atelier-nord.example", body="---------- Forwarded message ----------",
              **{"Forwarded-From": "Ethan Walsh <ethan.walsh@kestrel.example>"})
    assert vid(vd.resolve("nord", em, None, NORD, [])) == 7


def test_defensive_inputs():
    weird = [{"id": 1, "name": None, "vat": None, "email": None}, {"name": "no id"}, "garbage", {"id": 2, "vat": 12}]
    assert vd.resolve("nord", Email(id="X", client="nord", path=""), None, weird, None) == (None, "unknown")
    assert vd.resolve("nord", Email(id="X", client="nord", path=""), None, [], []) == (None, "unknown")


def test_normalise_name():
    assert vd.normalise_name("Aciers Durand S.A.") == "aciers durand"
    assert vd.normalise_name("GRANITE STATE  FASTENERS  INC") == "granite state fasteners"
    assert vd.normalise_name("Houblons d'Alsace") == "houblons d alsace"
    assert vd.normalise_name("Café & Fils SARL") == vd.normalise_name("Cafe et Fils")
    assert vd.normalise_name(None) == ""
