"""T02: settings and shared models."""
from __future__ import annotations

import json
from datetime import date
from decimal import Decimal

import pytest

from agent.config import Settings, get_settings, load_settings, reset_settings
from agent.models import (Attachment, Decision, Document, Email, ExtractedDoc, Line, Result,
                          SecuritySignals)

from conftest import SCHEMA, INBOX

jsonschema = pytest.importorskip("jsonschema")
VALIDATOR = jsonschema.Draft202012Validator(json.loads(SCHEMA.read_text()))


def _valid(line: str) -> dict:
    obj = json.loads(line)
    errors = sorted(VALIDATOR.iter_errors(obj), key=str)
    assert not errors, [e.message for e in errors]
    return obj


# --- config -----------------------------------------------------------------------------------

def test_defaults_with_empty_env():
    s = load_settings({})
    assert s.deadline_seconds == 1500 and s.workers == 4
    assert s.budget_sonnet_off == 1500 and s.budget_cloud_off == 1850
    assert (s.haiku_model, s.sonnet_model, s.local_model) == ("claude-haiku-5-5", "claude-sonnet-5-5", "local")
    assert not s.erp_enabled and not s.cloud_enabled and not s.local_enabled
    assert s.cloud_provider is None


def test_contract_variables_read():
    env = {"INBOX_DIR": "/in", "OUTPUT_FILE": "/out/r.jsonl", "ERP_URL": "http://erp:8069/",
           "ERP_TOKEN": "t", "ANTHROPIC_BASE_URL": "http://relay/", "ANTHROPIC_API_KEY": "k",
           "OPENAI_BASE_URL": "http://relay/v1", "OPENAI_API_KEY": "k2"}
    s = load_settings(env)
    assert s.inbox_dir == "/in" and s.output_file == "/out/r.jsonl"
    assert s.erp_url == "http://erp:8069"  # trailing slash removed
    assert s.anthropic_base_url == "http://relay"
    assert s.erp_enabled and s.anthropic_enabled and s.local_enabled
    assert s.cloud_provider == "anthropic"


@pytest.mark.parametrize("env,provider", [
    ({"GEMINI_API_KEY": "g"}, "gemini"),
    ({"GEMINI_API_KEY": "g", "ANTHROPIC_API_KEY": "a"}, "anthropic"),  # scoring path always wins
    ({"ANTHROPIC_API_KEY": "  "}, None),  # blank = unset
])
def test_provider_selection(env, provider):
    assert load_settings(env).cloud_provider == provider


@pytest.mark.parametrize("raw,expected", [("abc", 4), ("0", 4), ("-3", 4), ("8", 8), (" 2 ", 2), ("999", 4)])
def test_bad_tunables_fall_back(raw, expected):
    assert load_settings({"WORKERS": raw}).workers == expected


def test_sonnet_off_never_above_cloud_off():
    s = load_settings({"BUDGET_SONNET_OFF": "1900", "BUDGET_CLOUD_OFF": "1800"})
    assert s.budget_sonnet_off == 1800


def test_secrets_not_in_repr():
    s = load_settings({"ERP_TOKEN": "secret-erp", "ANTHROPIC_API_KEY": "secret-a",
                       "OPENAI_API_KEY": "secret-o", "GEMINI_API_KEY": "secret-g"})
    text = repr(s) + json.dumps(s.redacted())
    assert "secret" not in text
    assert s.redacted()["erp_token"] == "<set>"


def test_get_settings_cached_and_resettable(monkeypatch):
    reset_settings()
    monkeypatch.setenv("WORKERS", "3")
    assert get_settings().workers == 3
    monkeypatch.setenv("WORKERS", "5")
    assert get_settings().workers == 3  # read once
    reset_settings(Settings(workers=7))
    assert get_settings().workers == 7
    reset_settings()


# --- models -----------------------------------------------------------------------------------

def test_dataclasses_construct():
    a = Attachment("f.pdf", "application/pdf", b"%PDF" * 1000)
    assert "4000" in repr(a) and "%PDF" not in repr(a)
    e = Email(id="P1", client="nord", path="/x", attachments=[a])
    assert e.errors == [] and e.headers == {}
    Document(source="body", visible_text="x", hidden_text="", metadata={}, pages=1, ocr_used=False, error=None)
    line = Line("Steel", Decimal("2"), Decimal("4.785"), Decimal("20"), Decimal("9.57"))
    doc = ExtractedDoc(doc_type="invoice", lines=[line])
    assert doc.ibans == [] and doc.notes == [] and doc.tax_rate is None
    assert SecuritySignals().suspicious is False
    assert Decision("draft", "ok", "in_invoice").move_type == "in_invoice"


def test_mutable_defaults_not_shared():
    a, b = ExtractedDoc(), ExtractedDoc()
    a.lines.append(Line("x", Decimal(1), Decimal(1)))
    assert b.lines == []


def test_result_draft_line_validates():
    r = Result(id="P002", client="sud", decision="draft", doc_type="invoice", reason="Matches the purchase order.",
               vendor_id=2, invoice_number="F2026-5213", invoice_date=date(2026, 11, 7), due_date="2026-12-07",
               currency="eur", untaxed=Decimal("16077.04"), tax=Decimal("3215.405"), total=Decimal("19292.45"),
               po="PS01002", bill_id=5001, confidence=0.93)
    obj = _valid(r.to_json_line())
    assert obj["untaxed"] == "16077.04" and obj["tax"] == "3215.41"  # half up
    assert obj["invoice_date"] == "2026-11-07" and obj["currency"] == "EUR"
    assert obj["bill_id"] == 5001


def test_result_review_and_reject_lines_validate():
    review = Result(id="P003", client="nord", decision="review", doc_type="invoice",
                    reason="Unknown vendor for this company.", total=Decimal("96.89"), bill_id=12)
    obj = _valid(review.to_json_line())
    assert obj["bill_id"] is None  # bill_id only for draft
    reject = Result(id="P018", client="ouest", decision="reject", doc_type="other",
                    reason="Not a bill or credit note.", vendor_id=6)
    obj = _valid(reject.to_json_line())
    assert obj["vendor_id"] == 6 and obj["total"] is None


def test_result_never_crashes_on_bad_values():
    r = Result(id="X", client="nord", decision="approve", doc_type="bill", reason="",
               vendor_id="abc", invoice_date="not a date", due_date=12, untaxed="garbage",
               tax=Decimal("NaN"), total=float("inf"), confidence=float("nan"), bill_id=True)
    obj = _valid(r.to_json_line())
    assert obj["decision"] == "review" and obj["doc_type"] == "other"
    assert obj["vendor_id"] is None and obj["invoice_date"] is None and obj["due_date"] is None
    assert obj["untaxed"] is None and obj["tax"] is None and obj["total"] is None
    assert obj["confidence"] is None and obj["reason"]


@pytest.mark.parametrize("value,expected", [
    (Decimal("-185"), "-185.00"), (Decimal("-0.001"), "0.00"), (Decimal("1E+3"), "1000.00"),
    (Decimal("0.005"), "0.01"), ("1234.5", "1234.50"), (7, "7.00"),
])
def test_result_amount_formats(value, expected):
    obj = _valid(Result(id="X", client="nord", decision="review", doc_type="invoice", reason="r",
                        total=value).to_json_line())
    assert obj["total"] == expected


def test_result_confidence_clamped_and_reason_capped():
    obj = _valid(Result(id="X", client="nord", decision="review", doc_type="invoice",
                        reason="a  b\n c " * 200, confidence=1.7).to_json_line())
    assert obj["confidence"] == 1.0 and len(obj["reason"]) <= 400 and "\n" not in obj["reason"]


def test_expected_samples_roundtrip_through_result():
    """Every sample expected line, rebuilt as a Result, gives the same JSON values."""
    for raw in (INBOX / "expected.jsonl").read_text().splitlines():
        exp = json.loads(raw)
        r = Result(**{k: exp.get(k) for k in Result.__dataclass_fields__ if k in exp})
        got = _valid(r.to_json_line())
        for k, v in exp.items():
            assert got[k] == v, (exp["id"], k)


# --- review rework ---------------------------------------------------------------------------------

@pytest.mark.parametrize("bad", ["F\u20281", "F\u20291", "F\x851", "F\x1c1"])
def test_result_line_is_one_physical_line(bad):
    line = Result(id="X", client="nord", decision="review", doc_type="invoice", reason=f"r{bad}",
                  invoice_number=bad, po=bad).to_json_line()
    assert line.isascii() and len(line.splitlines()) == 1
    obj = json.loads(line)
    assert obj["invoice_number"] == bad and "\u2028" not in obj["reason"]


def test_result_unknown_client_is_schema_valid_and_noted():
    obj = _valid(Result(id="X", client="est", decision="review", doc_type="other", reason="r").to_json_line())
    assert obj["client"] in ("nord", "sud", "ouest") and "Unknown company folder" in obj["reason"]
    assert json.loads(Result(id="X", client=" Sud ", decision="review", doc_type="other",
                             reason="r").to_json_line())["client"] == "sud"


@pytest.mark.parametrize("v", [Decimal("1E+30"), 1e30, Decimal("-1E+15")])
def test_result_absurd_amount_is_null(v):
    line = Result(id="X", client="nord", decision="review", doc_type="invoice", reason="r", total=v).to_json_line()
    assert _valid(line)["total"] is None
