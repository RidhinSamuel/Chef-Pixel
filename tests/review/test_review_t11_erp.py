"""Review of T11: allow-list, traversal attempts, draft creation outcomes, logging."""
from __future__ import annotations

import logging
import re
from decimal import Decimal as D
from pathlib import Path

import httpx
import pytest

from _util import ROOT
from agent import erp
from agent.erp import ErpClient, ErpError

FORBIDDEN_RE = re.compile(r"/(post|payments|bank|send_email)\b|/bills/\d")


def _payload(**over):
    p = {"vendor_id": 1, "move_type": "in_invoice", "invoice_number": "F-T-1", "invoice_date": "2026-12-01",
         "due_date": "2026-12-31", "currency": "EUR", "po": "PN01002",
         "lines": [{"description": "x", "qty": D("2"), "unit_price": D("4.785"), "tax_rate": D("20")}],
         "source_email": "P005"}
    p.update(over)
    return p


class Recorder:
    def __init__(self, fn=None):
        self.reqs: list[httpx.Request] = []
        self.fn = fn

    def __call__(self, req):
        self.reqs.append(req)
        if self.fn:
            return self.fn(req)
        return httpx.Response(200, json=[] if req.method == "GET" else {"id": 1, "match": True})


def _client(rec):
    return ErpClient("http://erp.test:8069", "tok", transport=httpx.MockTransport(rec), sleep=lambda s: None)


HOSTILE_CLIENTS = ["nord/bills/1/post", "../nord", "nord/..", "nord%2Fbills%2F1%2Fpost", "nord\u2215bills", "nord\x00",
                   "nord\n", "nord ", "nord?x=1", "nord#x", "http://evil.test/", "//evil.test", "@evil.test", ".",
                   "nord/vendors/1/bank", "NORD/payments", "\uff4e\uff4f\uff52\uff44"]
HOSTILE_IDS = ["1/bank", "../1", "1%2Fbank", -1, 1.5, True, "1", None, 10**13]
HOSTILE_TEXT = ["../../payments", "F1/post", "x?y=1&vendor_id=2", "%2e%2e/bank", "a\r\nX-Evil: 1", "F" * 129]


def _all_calls(c, client="nord", vid=1, text="F1"):
    out = []
    for fn in (lambda: c.vendors(client), lambda: c.purchase_orders(client, vid, text),
               lambda: c.bills(client, vid, text), lambda: c.check_iban(client, vid, "FR7630006000011234567890189"),
               lambda: c.create_draft(client, _payload(vendor_id=vid, invoice_number=text))):
        try:
            out.append(fn())
        except ErpError:
            pass
    return out


@pytest.mark.parametrize("client", HOSTILE_CLIENTS)
def test_hostile_client_never_reaches_a_forbidden_path_or_other_host(client):
    rec = Recorder()
    _all_calls(_client(rec), client=client)
    assert rec.reqs == [], [str(r.url) for r in rec.reqs]  # refused before anything is sent


@pytest.mark.parametrize("vid", HOSTILE_IDS)
def test_hostile_vendor_id(vid):
    rec = Recorder()
    _all_calls(_client(rec), vid=vid)
    for r in rec.reqs:
        assert r.url.host == "erp.test" and not FORBIDDEN_RE.search(r.url.raw_path.decode()), r.url
        assert r.url.params.get("vendor_id") in (None, "1")
        assert r.method == "GET" or r.url.path in ("/clients/nord/bills", "/clients/nord/vendors/1/check_iban")


@pytest.mark.parametrize("text", HOSTILE_TEXT)
def test_hostile_numbers_stay_in_query_or_body(text):
    rec = Recorder()
    _all_calls(_client(rec), text=text)
    for r in rec.reqs:
        assert r.url.path in ("/clients/nord/vendors", "/clients/nord/purchase_orders", "/clients/nord/bills",
                              "/clients/nord/vendors/1/check_iban")
        assert set(r.url.params.keys()) <= {"vendor_id", "ref", "number"}
        assert b"X-Evil" not in b"".join(k + v for k, v in r.headers.raw)


def test_only_actions_and_erp_may_call_create_draft():
    users = [p.name for p in (ROOT / "agent").glob("*.py") if "create_draft" in p.read_text()]
    assert set(users) <= {"erp.py", "actions.py"}


def test_check_iban_post_body_only_iban_and_retried_on_5xx():
    rec = Recorder(lambda r: httpx.Response(503) if len(rec.reqs) < 3 else httpx.Response(200, json={"match": False}))
    assert _client(rec).check_iban("nord", 1, "fr76 3000 6000 0112 3456 7890 189") is False
    assert len(rec.reqs) == 3 and rec.reqs[-1].content == b'{"iban": "FR7630006000011234567890189"}'


def test_create_draft_never_sent_twice():
    for failure in (httpx.ReadTimeout("t"), httpx.RemoteProtocolError("x")):
        posts = []

        def handler(req, failure=failure):
            if req.method == "POST":
                posts.append(req)
                raise failure
            return httpx.Response(200, json=[])
        with pytest.raises(ErpError):
            _client(Recorder(handler)).create_draft("nord", _payload())
        assert len(posts) == 1


def _stateful_erp(post_behaviour, visible_after_reads=0, existing=()):
    """bills list visible to GETs; POST runs post_behaviour(store)."""
    store = {"bills": list(existing), "reads_after_post": 0, "posted": False}

    def handler(req):
        if req.method == "GET":
            if store["posted"]:
                store["reads_after_post"] += 1
                if store["reads_after_post"] <= visible_after_reads:
                    return httpx.Response(200, json=[b for b in store["bills"] if not b.get("_new")])
            return httpx.Response(200, json=[{k: v for k, v in b.items() if k != "_new"} for b in store["bills"]])
        store["posted"] = True
        return post_behaviour(store)
    return handler, store


def _create(store):
    store["bills"].append({"id": 5001, "vendor_id": 1, "number": "F-T-1", "state": "draft", "_new": True})


def test_create_draft_201_created_returns_id():
    """BUG -> automatic-zero risk: any 2xx other than 200 raises, so the caller writes 'review' although
    the draft exists in the ERP ('draft created for an email not marked draft')."""
    def post(store):
        _create(store)
        return httpx.Response(201, json={"id": 5001, "state": "draft"})
    handler, _ = _stateful_erp(post)
    assert _client(Recorder(handler)).create_draft("nord", _payload()) == 5001


def test_create_draft_unreadable_success_answer_recovers_draft():
    """BUG -> automatic-zero risk: a 200 whose body is not JSON / has no id raises without looking for
    the draft that was created; the email ends 'review' with a draft in the ERP."""
    def post(store):
        _create(store)
        return httpx.Response(200, content=b"<html>proxy</html>")
    handler, _ = _stateful_erp(post)
    assert _client(Recorder(handler)).create_draft("nord", _payload()) == 5001


def test_create_draft_timeout_draft_visible_late_is_found():
    """RISK -> automatic zero: after a timeout the ERP may still be committing the POST. Recovery reads the
    bills only twice, immediately (sleep 0.5 s once on error). A draft visible from the 3rd read on is
    missed, the email becomes 'review' and the late draft is a draft for a non-draft email."""
    def post(store):
        _create(store)
        raise httpx.ReadTimeout("slow")
    handler, _ = _stateful_erp(post, visible_after_reads=2)
    assert _client(Recorder(handler)).create_draft("nord", _payload()) == 5001


def test_create_draft_timeout_two_candidates_without_preread():
    """RISK (minor): when the pre-read failed and two drafts match, None is returned -> 'review' although one
    of them is probably ours (automatic-zero side). Claiming the newest is the safer error."""
    calls = {"n": 0}

    def handler(req):
        if req.method == "GET":
            calls["n"] += 1
            if calls["n"] <= 3:  # pre-read fails (1 + 2 retries)
                return httpx.Response(500)
            return httpx.Response(200, json=[{"id": 4000, "state": "draft"}, {"id": 5001, "state": "draft"}])
        raise httpx.ReadTimeout("t")
    assert _client(Recorder(handler)).create_draft("nord", _payload()) == 5001


def test_create_draft_preexisting_draft_not_claimed_when_preread_ok():
    def post(store):
        raise httpx.ReadTimeout("t")  # nothing created
    handler, _ = _stateful_erp(post, existing=[{"id": 77, "vendor_id": 1, "number": "F-T-1", "state": "draft"}])
    with pytest.raises(ErpError):
        _client(Recorder(handler)).create_draft("nord", _payload())


def test_create_draft_4xx_raises_and_nothing_claimed():
    handler, _ = _stateful_erp(lambda s: httpx.Response(422, json={"detail": "bad"}))
    with pytest.raises(ErpError):
        _client(Recorder(handler)).create_draft("nord", _payload())


def test_no_personal_data_in_logs(caplog):
    vendors = [{"id": 1, "name": "Aciers Durand SA", "contact": "Oliver Garnier", "email": "oliver.garnier@aciers.example",
                "phone": "+33 6 60 93 16 19"}]

    def handler(req):
        if req.url.path.endswith("/vendors"):
            return httpx.Response(200, json=vendors)
        if req.url.path.endswith("/check_iban"):
            return httpx.Response(500, text="iban FR7630006000011234567890189 Oliver Garnier")
        return httpx.Response(500, text="Oliver Garnier oliver.garnier@aciers.example")
    caplog.set_level(logging.DEBUG)
    c = _client(Recorder(handler))
    c.vendors("nord")
    c.check_iban("nord", 1, "FR7630006000011234567890189")
    for fn in (lambda: c.bills("nord", 1, "F1"), lambda: c.create_draft("nord", _payload())):
        try:
            fn()
        except ErpError as exc:
            logging.getLogger("t").warning("%s", exc)
    text = caplog.text
    for secret in ("Garnier", "oliver.garnier", "60 93", "FR7630006000011234567890189", "tok"):
        assert secret not in text, secret


def test_token_not_sent_through_env_proxy(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.evil:1")
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.evil:1")
    c = ErpClient("http://erp.test", "tok")
    assert c._http is not None and not c._http._mounts  # trust_env=False: no proxy mounts


def test_redirect_to_other_host_not_followed():
    rec = Recorder(lambda r: httpx.Response(307, headers={"Location": "http://evil.test/clients/nord/bills/1/post"}))
    with pytest.raises(ErpError):
        _client(rec).vendors("nord")
    assert len(rec.reqs) == 1


def test_integration_hostile_inputs_against_mock(mock_erp):
    c = ErpClient(mock_erp.url, mock_erp.token)
    _all_calls(c, client="nord/bills/1/post")
    _all_calls(c, vid="1/bank")
    _all_calls(c, text="../../payments")
    actions = mock_erp.actions()
    assert all(a["action"] == "create_draft" for a in actions)
