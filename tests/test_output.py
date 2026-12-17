import json

import jsonschema

from agent.models import Decision, Email
from agent.output import DRAFT_FAILED_REASON, ResultWriter, build_result, fallback_result
from tests._p3 import ROOT, invoice, vendor

SCHEMA = json.loads((ROOT / "schema" / "result.schema.json").read_text())
EM = Email(id="P1", client="nord", path="")


def test_one_line_per_id_and_schema(tmp_path):
    w = ResultWriter(str(tmp_path / "r.jsonl"))
    assert w.write(build_result(EM, invoice(), vendor("nord", 1), Decision("draft", "ok", "in_invoice"), 5001))
    assert not w.write(fallback_result("nord", "P1", "late"))
    assert w.write(fallback_result("nord", "P2", "late"))
    w.close()
    lines = [json.loads(l) for l in (tmp_path / "r.jsonl").read_text().splitlines()]
    assert [l["id"] for l in lines] == ["P1", "P2"]
    for l in lines:
        jsonschema.validate(l, SCHEMA)
    assert lines[0]["bill_id"] == 5001 and lines[0]["total"] == "1961.40" and lines[0]["vendor_id"] == 1


def test_draft_without_bill_id_becomes_review():
    r = build_result(EM, invoice(), vendor("nord", 1), Decision("draft", "ok", "in_invoice"), None).to_dict()
    assert r["decision"] == "review" and r["reason"] == DRAFT_FAILED_REASON and r["bill_id"] is None


def test_review_keeps_fields_and_never_a_bill_id():
    r = build_result(EM, invoice(), None, Decision("review", "x"), 99).to_dict()
    assert r["bill_id"] is None and r["invoice_number"] == "F1" and r["vendor_id"] is None
