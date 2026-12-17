import json
import threading
import time

import pytest

from agent import llm, runner
from agent.config import load_settings
from agent.erp import ErpClient
from tests._p3 import EXPECTED, ROOT, FakeErp


@pytest.fixture(autouse=True)
def no_models(monkeypatch):
    monkeypatch.setattr(llm, "cloud_available", lambda tier="fast": False)
    monkeypatch.setattr(llm, "local_available", lambda: False)


def _settings(tmp_path, inbox=ROOT / "inbox", deadline=1500):
    return load_settings({"INBOX_DIR": str(inbox), "OUTPUT_FILE": str(tmp_path / "out.jsonl"),
                          "DEADLINE_SECONDS": str(deadline)})


def _lines(tmp_path):
    return [json.loads(l) for l in (tmp_path / "out.jsonl").read_text().splitlines()]


def test_full_sample_run_against_mock_erp(tmp_path, mock_erp):
    erp = ErpClient(mock_erp.url, mock_erp.token)
    summary = runner.run(_settings(tmp_path), erp)
    lines = _lines(tmp_path)
    assert summary["missing"] == 0 and len(lines) == 20
    for l in lines:
        assert l["decision"] == EXPECTED[l["id"]]["decision"], l
    actions = mock_erp.actions()
    assert {a["action"] for a in actions} == {"create_draft"}
    drafts = {l["id"]: l["bill_id"] for l in lines if l["decision"] == "draft"}
    assert {a["payload"]["source_email"]: a["payload"]["id"] for a in actions} == drafts


def test_a_crash_gives_a_review_line(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(runner.facts, "extract_facts", boom)
    runner.run(_settings(tmp_path), FakeErp())
    lines = _lines(tmp_path)
    assert len(lines) == 20 and {l["decision"] for l in lines} == {"review"}


def test_erp_down_still_writes_every_line_and_no_draft(tmp_path):
    erp = FakeErp(fail={"vendors", "bills", "purchase_orders", "create_draft"})
    runner.run(_settings(tmp_path), erp)
    lines = _lines(tmp_path)
    assert len(lines) == 20 and all(l["decision"] != "draft" for l in lines)


def test_no_create_draft_with_less_than_60_seconds_left(tmp_path):
    erp = FakeErp()
    t = [0.0]
    settings = _settings(tmp_path, deadline=50)  # 50 s < 60 s: no draft may start
    runner.run(settings, erp, clock=lambda: t[0])
    assert erp.created == []
    lines = _lines(tmp_path)
    assert len(lines) == 20 and all(l["decision"] != "draft" for l in lines)


def test_stuck_phase_a_gets_fallback_after_deadline(tmp_path):
    real = runner.phase_a
    release = threading.Event()

    def slow(work, *a, **k):
        if work.email_id == "P001":
            release.wait(30)
        return real(work, *a, **k)
    erp = FakeErp()
    start = time.monotonic()
    summary = runner.run(_settings(tmp_path, deadline=10), erp, phase_a_fn=slow)
    release.set()
    lines = _lines(tmp_path)
    assert len(lines) == 20 and time.monotonic() - start < 25
    p1 = next(l for l in lines if l["id"] == "P001")
    assert p1["decision"] == "review" and summary["stragglers"] == 1


def test_watchdog_never_writes_for_in_flight_draft(tmp_path):
    w = runner.EmailWork("nord", "x", "P1")
    state = runner._State(runner.ResultWriter(str(tmp_path / "o.jsonl")))
    state.in_flight = "P1"
    assert runner._write_fallbacks(state, [w, runner.EmailWork("nord", "y", "P2")], "late") == 1
    assert not state.writer.has("P1") and state.writer.has("P2")


def test_duplicate_ids_across_companies_one_line(tmp_path):
    inbox = tmp_path / "inbox"
    for c in ("nord", "sud"):
        (inbox / c).mkdir(parents=True)
        (inbox / c / "D1.eml").write_bytes((ROOT / "inbox" / "nord" / "P007.eml").read_bytes())
    erp = FakeErp()
    runner.run(_settings(tmp_path, inbox=inbox), erp)
    assert len(_lines(tmp_path)) == 1 and len(erp.created) <= 1
