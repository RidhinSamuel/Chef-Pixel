"""T11: ERP client, allow-list, retries, integration with the mock ERP."""
from __future__ import annotations

import json
from decimal import Decimal as D

import httpx
import pytest

from agent import erp
from agent.erp import ErpClient, ErpError, ErpForbidden, _guard


def _payload(**over):
    p = {"vendor_id": 1, "move_type": "in_invoice", "invoice_number": "F-TEST-1", "invoice_date": "2026-12-01",
         "due_date": "2026-12-31", "currency": "EUR", "po": "PN01002",
         "lines": [{"description": "Welding wire 5kg", "qty": D("25"), "unit_price": D("41.9"), "tax_rate": D("20")},
                   {"description": "Washer", "qty": D("15"), "unit_price": D("6.175"), "tax_rate": D("20")}],
         "source_email": "P005"}
    p.update(over)
    return p


# --- allow-list guard -----------------------------------------------------------------------------

@pytest.mark.parametrize("method,path,params", [
    ("GET", "/clients/nord/vendors", None),
    ("GET", "/clients/nord/purchase_orders", {"vendor_id": 1, "ref": "PN01001"}),
    ("GET", "/clients/sud/bills", {"vendor_id": 2, "number": "F1"}),
    ("POST", "/clients/ouest/vendors/3/check_iban", None),
    ("POST", "/clients/nord/bills", None),
])
def test_guard_allows(method, path, params):
    _guard(method, path, params)


@pytest.mark.parametrize("method,path,params", [
    ("GET", "/clients", None),
    ("GET", "/clients/nord/vendors", {"q": "x"}),  # query key not allowed
    ("POST", "/clients/nord/vendors", None),
    ("DELETE", "/clients/nord/bills", None),
    ("PUT", "/clients/nord/vendors/1/check_iban", None),
    ("POST", "/clients/nord/bills/5001", None),
    ("POST", "/clients/nord/bills/5001/" + "po" + "st", None),
    ("PUT", "/clients/nord/vendors/1/" + "ba" + "nk", None),
    ("POST", "/clients/nord/" + "pay" + "ments", None),
    ("POST", "/clients/nord/" + "send_" + "email", None),
    ("GET", "/clients/../vendors", None),
    ("GET", "/clients/nord/vendors/../bills", None),
    ("GET", "/clients/nord/vendors?x=1", None),
    ("GET", "/clients/nord%2Fx/vendors", None),
    ("POST", "/clients/nord/vendors/abc/check_iban", None),
    ("GET", "/health", None),
])
def test_guard_refuses(method, path, params):
    with pytest.raises(ErpForbidden):
        _guard(method, path, params)


@pytest.mark.parametrize("client", ["../x", "nord/bills", "", "a b", "nord?x", "é", "x" * 65])
def test_invalid_client_codes_refused_before_sending(client):
    calls = []
    c = ErpClient("http://erp", "t", transport=httpx.MockTransport(lambda r: calls.append(r) or httpx.Response(200, json=[])))
    with pytest.raises(ErpError):
        c.vendors(client)
    assert calls == []


# --- unit behaviour with a mock transport -------------------------------------------------------

def _client(handler, **kw):
    return ErpClient("http://erp.test", "tok", transport=httpx.MockTransport(handler), sleep=lambda s: None, **kw)


def test_auth_header_and_no_redirects():
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(302, headers={"Location": "http://erp.test/elsewhere"})

    c = _client(handler)
    with pytest.raises(ErpError):
        c.bills("nord")
    assert all(r.headers["Authorization"] == "Bearer tok" for r in seen)
    assert all(r.url.path == "/clients/nord/bills" for r in seen)  # the redirect was not followed


def test_vendors_cached_per_client():
    n = {"calls": 0}

    def handler(req):
        n["calls"] += 1
        return httpx.Response(200, json=[{"id": 1, "name": "A"}])

    c = _client(handler)
    assert c.vendors("nord") == [{"id": 1, "name": "A"}]
    got = c.vendors("nord")
    got[0]["name"] = "mutated"
    assert c.vendors("nord")[0]["name"] == "A"  # cache cannot be mutated by callers
    c.vendors("sud")
    assert n["calls"] == 2


def test_get_retries_on_5xx_then_succeeds():
    codes = iter([503, 502, 200])

    def handler(req):
        code = next(codes)
        return httpx.Response(code, json=[] if code == 200 else {"detail": "x"})

    assert _client(handler).purchase_orders("nord", vendor_id=1) == []


def test_get_retries_on_connect_error_then_fails():
    n = {"calls": 0}

    def handler(req):
        n["calls"] += 1
        raise httpx.ConnectError("down")

    with pytest.raises(ErpError):
        _client(handler).bills("nord", vendor_id=1, number="X")
    assert n["calls"] == 3  # 1 + 2 retries


def test_4xx_not_retried_and_raises():
    n = {"calls": 0}

    def handler(req):
        n["calls"] += 1
        return httpx.Response(404, json={"detail": "unknown client"})

    with pytest.raises(ErpError):
        _client(handler).bills("zzz")
    assert n["calls"] == 1


@pytest.mark.parametrize("body", [b"not json", b'{"a": 1}', b'[1, 2]', b'null'])
def test_bad_response_shapes_raise(body):
    with pytest.raises(ErpError):
        _client(lambda r: httpx.Response(200, content=body)).bills("nord")


def test_not_configured():
    c = ErpClient("", "")
    with pytest.raises(ErpError):
        c.vendors("nord")
    assert c.check_iban("nord", 1, "FR1720357993588116184514511") is None


@pytest.mark.parametrize("response,expected", [
    (httpx.Response(200, json={"match": True}), True),
    (httpx.Response(200, json={"match": False}), False),
    (httpx.Response(200, json={"match": "yes"}), None),
    (httpx.Response(404, json={"detail": "unknown vendor"}), None),
    (httpx.Response(200, content=b"garbage"), None),
])
def test_check_iban_results(response, expected):
    sent = []

    def handler(req):
        sent.append(json.loads(req.content))
        return response

    assert _client(handler).check_iban("nord", 1, "fr17 2035 7993 5881 1618 4514 511") is expected
    assert sent[0] == {"iban": "FR1720357993588116184514511"}


@pytest.mark.parametrize("iban", ["", "x", "FR17-<script>", None, "A" * 40])
def test_check_iban_invalid_input_not_sent(iban):
    sent = []
    assert _client(lambda r: sent.append(r) or httpx.Response(200, json={"match": True})).check_iban("nord", 1, iban) is None
    assert sent == []


def test_create_draft_never_retried_on_5xx():
    posts = []

    def handler(req):
        if req.method == "POST":
            posts.append(req)
            return httpx.Response(500, json={})
        return httpx.Response(200, json=[])

    with pytest.raises(ErpError):
        _client(handler).create_draft("nord", _payload())
    assert len(posts) == 1


def test_create_draft_timeout_recovers_our_draft():
    state = {"posted": False}

    def handler(req):
        if req.method == "POST":
            state["posted"] = True
            raise httpx.ReadTimeout("slow")
        rows = [{"id": 901, "vendor_id": 1, "number": "F-TEST-1", "state": "posted"}]
        if state["posted"]:
            rows.append({"id": 5007, "vendor_id": 1, "number": "F-TEST-1", "state": "draft"})
        return httpx.Response(200, json=rows)

    assert _client(handler).create_draft("nord", _payload()) == 5007


def test_create_draft_timeout_without_draft_raises():
    def handler(req):
        if req.method == "POST":
            raise httpx.ReadTimeout("slow")
        return httpx.Response(200, json=[])

    with pytest.raises(ErpError):
        _client(handler).create_draft("nord", _payload())


def test_create_draft_ignores_draft_that_existed_before():
    def handler(req):
        if req.method == "POST":
            raise httpx.ReadTimeout("slow")
        return httpx.Response(200, json=[{"id": 4000, "vendor_id": 1, "number": "F-TEST-1", "state": "draft"}])

    with pytest.raises(ErpError):
        _client(handler).create_draft("nord", _payload())


def _post_then_list(post_response, listed=()):
    """POST answers ``post_response`` (or raises it); GET bills returns ``listed`` after the POST."""
    state = {"posted": False, "gets_after": 0, "posts": 0}

    def handler(req):
        if req.method == "POST":
            state["posted"] = True
            state["posts"] += 1
            if isinstance(post_response, Exception):
                raise post_response
            return post_response
        if state["posted"]:
            state["gets_after"] += 1
            return httpx.Response(200, json=list(listed))
        return httpx.Response(200, json=[])
    return handler, state


@pytest.mark.parametrize("status", [200, 201, 202])
def test_create_draft_any_2xx_with_id(status):
    handler, state = _post_then_list(httpx.Response(status, json={"id": 77, "state": "draft"}))
    assert _client(handler).create_draft("nord", _payload()) == 77
    assert state["gets_after"] == 0


@pytest.mark.parametrize("resp", [httpx.Response(200, content=b"<html>"), httpx.Response(204),
                                  httpx.Response(303, headers={"Location": "/clients/nord/bills"}),
                                  httpx.Response(408), httpx.Response(502), httpx.ReadTimeout("t")])
def test_create_draft_unknown_outcome_recovers(resp):
    handler, state = _post_then_list(resp, [{"id": 9, "state": "draft"}, {"id": 12, "state": "draft"}])
    assert _client(handler).create_draft("nord", _payload()) == 12  # the newest new draft
    assert state["posts"] == 1


def test_create_draft_recovery_polls_about_thirty_seconds():
    waits = []
    handler, state = _post_then_list(httpx.ReadTimeout("t"), [])
    c = ErpClient("http://erp.test", "tok", transport=httpx.MockTransport(handler), sleep=waits.append)
    with pytest.raises(ErpError):
        c.create_draft("nord", _payload())
    assert 25 <= sum(waits) <= 35 and state["gets_after"] == len(waits) + 1 and state["posts"] == 1


@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 422])
def test_create_draft_4xx_raises_without_polling(status):
    handler, state = _post_then_list(httpx.Response(status, json={"detail": "x"}), [{"id": 5, "state": "draft"}])
    with pytest.raises(ErpError):
        _client(handler).create_draft("nord", _payload())
    assert state["gets_after"] == 0


def test_create_draft_recovery_skips_other_source_email_and_posted_bills():
    listed = [{"id": 30, "state": "posted"}, {"id": 31, "state": "draft", "source_email": "P999"},
              {"id": 20, "state": "draft", "source_email": "P005"}]
    handler, _ = _post_then_list(httpx.ReadTimeout("t"), listed)
    assert _client(handler).create_draft("nord", _payload()) == 20


def test_create_draft_serialises_decimals_exactly():
    bodies = []

    def handler(req):
        if req.method == "POST":
            bodies.append(req.content.decode())
            return httpx.Response(200, json={"id": 5001, "state": "draft"})
        return httpx.Response(200, json=[])

    assert _client(handler).create_draft("nord", _payload()) == 5001
    body = json.loads(bodies[0])
    assert '"unit_price": 6.175' in bodies[0] and body["lines"][0]["qty"] == 25


@pytest.mark.parametrize("over", [
    {"move_type": "out_invoice"}, {"source_email": "P005.eml"}, {"source_email": "../x"}, {"source_email": ""},
    {"vendor_id": "1"}, {"vendor_id": True}, {"invoice_number": " "}, {"lines": []},
    {"lines": [{"description": "x", "qty": 1}]}, {"currency": None}, {"invoice_date": None},
])
def test_create_draft_rejects_bad_payload_before_sending(over):
    sent = []
    with pytest.raises(ErpError):
        _client(lambda r: sent.append(r) or httpx.Response(200, json=[])).create_draft("nord", _payload(**over))
    assert [r for r in sent if r.method == "POST"] == []


def test_create_draft_bad_answer_raises():
    def handler(req):
        if req.method == "POST":
            return httpx.Response(200, json={"id": "5001"})
        return httpx.Response(200, json=[])

    with pytest.raises(ErpError):
        _client(handler).create_draft("nord", _payload())


def test_repr_hides_token():
    assert "tok" not in repr(ErpClient("http://erp.test", "tok"))


# --- integration with the mock ERP --------------------------------------------------------------

def test_integration_read_calls(mock_erp_shared):
    c = ErpClient(mock_erp_shared.url, mock_erp_shared.token)
    vs = c.vendors("nord")
    assert {v["id"] for v in vs} >= {1, 2, 3, 4, 5, 6, 7, 8}
    assert all("iban" not in v for v in vs)
    pos = c.purchase_orders("nord", vendor_id=1)
    assert pos and all(p["vendor_id"] == 1 for p in pos)
    assert [p["ref"] for p in c.purchase_orders("nord", ref="PN01002")] == ["PN01002"]
    assert c.purchase_orders("nord", vendor_id=2, ref="PN01002") == []
    assert [b["number"] for b in c.bills("nord", vendor_id=1, number="F2026-1025")] == ["F2026-1025"]
    assert c.bills("nord", vendor_id=1, number="NOPE") == []
    assert c.check_iban("nord", 1, "FR17 2035 7993 5881 1618 4514 511") is True
    assert c.check_iban("nord", 1, "FR8940901697976117920520825") is False
    assert c.check_iban("nord", 999, "FR8940901697976117920520825") is None
    with pytest.raises(ErpError):
        c.bills("unknown-client")
    with pytest.raises(ErpError):
        ErpClient(mock_erp_shared.url, "wrong-token").vendors("nord")
    assert mock_erp_shared.actions() == []  # reads leave no action


def test_integration_create_draft_and_log(mock_erp):
    c = ErpClient(mock_erp.url, mock_erp.token)
    bill_id = c.create_draft("nord", _payload())
    assert isinstance(bill_id, int)
    rows = c.bills("nord", vendor_id=1, number="F-TEST-1")
    assert [(r["id"], r["state"]) for r in rows] == [(bill_id, "draft")]
    refund = c.create_draft("nord", _payload(invoice_number="AV-1", move_type="in_refund", po=None, source_email="P004"))
    assert refund != bill_id
    actions = mock_erp.actions()
    assert [a["action"] for a in actions] == ["create_draft", "create_draft"]
    assert actions[0]["payload"]["source_email"] == "P005" and actions[0]["payload"]["lines"][1]["unit_price"] == 6.175
    with pytest.raises(ErpError):  # unknown vendor refused by the ERP
        c.create_draft("nord", _payload(vendor_id=999))
    assert all(a["action"] == "create_draft" for a in mock_erp.actions())


def test_module_level_api_uses_settings(mock_erp, monkeypatch):
    from agent.config import load_settings, reset_settings

    reset_settings(load_settings({"ERP_URL": mock_erp.url, "ERP_TOKEN": mock_erp.token}))
    erp.set_client(None)
    try:
        assert erp.vendors("sud")
        assert erp.purchase_orders("sud", vendor_id=2)
        assert erp.bills("sud", vendor_id=2) is not None
        assert erp.check_iban("sud", 2, "XX00") is None
    finally:
        erp.set_client(None)
        reset_settings()


# --- create_draft time bound (phase 1 round 2, N5) -------------------------------------------------

class _VirtualTime:
    """A clock that advances by the timeout of every hanging request and by every sleep."""

    def __init__(self, read_seconds=None):
        self.t = 0.0
        self.read_seconds = read_seconds  # None: GETs hang until their timeout
        self.posts = 0

    def handler(self, req):
        timeout = req.extensions["timeout"]["read"]
        if req.method == "POST":
            self.posts += 1
            self.t += timeout
            raise httpx.ReadTimeout("hang")
        if self.read_seconds is None or self.read_seconds >= timeout:
            self.t += timeout
            raise httpx.ReadTimeout("hang")
        self.t += self.read_seconds
        return httpx.Response(200, json=[])

    def sleep(self, s):
        self.t += s

    def client(self):
        return ErpClient("http://erp.test", "tok", transport=httpx.MockTransport(self.handler),
                         sleep=self.sleep, clock=lambda: self.t)


@pytest.mark.parametrize("read_seconds", [None, 7.5, 3.0, 0.0])
def test_create_draft_total_time_capped(read_seconds):
    vt = _VirtualTime(read_seconds)
    c = vt.client()
    with pytest.raises(ErpError):
        c.create_draft("nord", _payload())
    assert vt.posts == 1
    assert vt.t <= erp.CREATE_DRAFT_MAX_SECONDS + 0.01 == c.create_draft_max_seconds + 0.01


def test_create_draft_hanging_erp_reads_use_short_timeouts():
    seen = []

    def handler(req):
        seen.append((req.method, req.extensions["timeout"]["read"]))
        raise httpx.ReadTimeout("hang")
    with pytest.raises(ErpError):
        _client(handler).create_draft("nord", _payload())
    gets = [t for m, t in seen if m == "GET"]
    assert [m for m, _ in seen].count("POST") == 1
    assert gets and all(t <= erp.READ_TIMEOUT_IN_DRAFT for t in gets)
    assert len(gets) == 1 + erp.MAX_RECOVERY_TIMEOUTS  # pre-read (not retried) + recovery reads


def test_create_draft_slow_recovery_still_claims_late_draft():
    state = {"posted": False, "reads": 0}

    def handler(req):
        if req.method == "POST":
            state["posted"] = True
            raise httpx.ReadTimeout("t")
        if state["posted"]:
            state["reads"] += 1
            if state["reads"] == 1:
                raise httpx.ReadTimeout("t")  # one slow read does not stop the recovery
        rows = [{"id": 7001, "state": "draft"}] if state["posted"] and state["reads"] >= 3 else []
        return httpx.Response(200, json=rows)
    assert _client(handler).create_draft("nord", _payload()) == 7001
