"""Review of T02: settings and Result lines."""
from __future__ import annotations

import json
from datetime import date
from decimal import Decimal as D

import pytest

from _util import SCHEMA
from agent.config import load_settings
from agent.models import Result

jsonschema = pytest.importorskip("jsonschema")
VALIDATOR = jsonschema.Draft202012Validator(json.loads(SCHEMA.read_text()))


def _line(**kw):
    base = dict(id="P100", client="nord", decision="draft", doc_type="invoice", reason="ok", bill_id=5001)
    base.update(kw)
    return Result(**base).to_json_line()


@pytest.mark.parametrize("kw", [
    dict(decision="draft", vendor_id=1, invoice_number="F1", invoice_date=date(2026, 12, 1), due_date="2026-12-31",
         currency="eur", untaxed=D("100"), tax=D("20.005"), total=D("120.01"), po="PN1", confidence=0.93),
    dict(decision="review", bill_id=77, total="1 234,50"),
    dict(decision="reject", doc_type="other", vendor_id="6"),
    dict(decision="draft", doc_type="credit_note", untaxed=D("-185"), tax=D("-37"), total=D("-222")),
])
def test_examples_validate(kw):
    obj = json.loads(_line(**kw))
    assert list(VALIDATOR.iter_errors(obj)) == []
    if obj["decision"] != "draft":
        assert obj["bill_id"] is None


def test_half_up_in_output():
    obj = json.loads(_line(tax=D("0.005"), untaxed=D("2.675"), total=D("-0.005")))
    assert (obj["tax"], obj["untaxed"], obj["total"]) == ("0.01", "2.68", "-0.01")


@pytest.mark.parametrize("value", [D("1E+30"), 1e30, D("123456789012345678901234567.5")])
def test_result_huge_amount_never_raises(value):
    """BUG: fmt_amount quantize raises decimal.InvalidOperation above 28 significant digits."""
    obj = json.loads(_line(total=value))
    assert list(VALIDATOR.iter_errors(obj)) == []


@pytest.mark.parametrize("bad", ["F2026\u20281", "F2026\u20291", "F2026\x851", "F2026\x1c1"])
def test_result_line_survives_splitlines(bad):
    """BUG: ensure_ascii=False leaves U+2028/U+2029/U+0085 raw; str.splitlines() (used by eval/score.py and
    by most JSONL readers) then cuts the result line in pieces. Values come from attacker-controlled text."""
    s = _line(invoice_number=bad, po=bad)
    assert len(s.splitlines()) == 1
    assert json.loads(s.splitlines()[0])["invoice_number"] == bad


def test_reason_one_line_no_control_chars():
    obj = json.loads(_line(reason="a\nb\r\nc\u2028d\x85e" + "x" * 1000))
    assert "\n" not in obj["reason"] and len(obj["reason"]) <= 400


def test_settings_missing_vars_disable_tiers():
    s = load_settings({})
    assert not (s.erp_enabled or s.cloud_enabled or s.local_enabled)
    s = load_settings({"ANTHROPIC_API_KEY": "k", "GEMINI_API_KEY": "g"})
    assert s.cloud_provider == "anthropic"


def test_settings_secrets_never_in_repr_or_redacted():
    s = load_settings({"ERP_TOKEN": "tok-XYZ", "ANTHROPIC_API_KEY": "sk-XYZ", "OPENAI_API_KEY": "ok-XYZ",
                       "GEMINI_API_KEY": "gm-XYZ"})
    blob = repr(s) + json.dumps(s.redacted())
    assert "XYZ" not in blob


@pytest.mark.parametrize("raw", ["abc", "-5", "1e3", "999999999", " "])
def test_settings_bad_tunables(raw):
    s = load_settings({"WORKERS": raw, "DEADLINE_SECONDS": raw})
    assert s.workers == 4 and s.deadline_seconds == 1500
