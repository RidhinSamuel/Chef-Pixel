"""ERP client (ARCHITECTURE section 6, ticket T11).

Only five calls exist. Every request goes through :func:`_guard`, an allow-list of
(method, path pattern, query keys); anything else raises :class:`ErpForbidden` before a byte is
sent. Redirects are never followed (a redirect could point elsewhere). Personal fields of vendors
(contact, email, phone) are never logged.

``create_draft`` must only be called from ``agent/actions.py`` for a final ``draft`` decision.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from decimal import Decimal
from typing import Any, Callable
from urllib.parse import quote

import httpx

from .config import get_settings

__all__ = [
    "ErpError",
    "ErpForbidden",
    "ErpClient",
    "get_client",
    "set_client",
    "vendors",
    "purchase_orders",
    "bills",
    "check_iban",
    "create_draft",
]

log = logging.getLogger(__name__)

TIMEOUT_SECONDS = 20.0
GET_RETRIES = 2
RETRY_BACKOFF = (0.5, 1.5)
MAX_RESPONSE_BYTES = 20 * 1024 * 1024
# After an unknown create_draft outcome: waits between reads of the bills (about 30 s in all; the
# first read is immediate). A late commit on the ERP side is still found.
RECOVERY_WAITS = (0.5, 1.0, 2.0, 4.0, 6.0, 8.0, 8.0)
RECOVERY_SECONDS = sum(RECOVERY_WAITS)
# Worst case of one create_draft call (pre-read, POST, recovery), wall clock. The runner (T15) must
# not start a create_draft with less than this left before its own deadline, and must never write a
# fallback line for an email whose create_draft is still in flight.
CREATE_DRAFT_MAX_SECONDS = 60.0
READ_TIMEOUT_IN_DRAFT = 8.0  # per read inside create_draft (pre-read and recovery reads)
MAX_RECOVERY_TIMEOUTS = 2  # consecutive read timeouts in recovery: the ERP hangs, stop polling

_SEG = r"[A-Za-z0-9_-]{1,64}"
_ID = r"[0-9]{1,12}"
# The allow-list: (method, full-path regex, allowed query keys). Nothing else can be called.
_ALLOWED: tuple[tuple[str, re.Pattern[str], frozenset[str]], ...] = (
    ("GET", re.compile(rf"/clients/{_SEG}/vendors"), frozenset()),
    ("GET", re.compile(rf"/clients/{_SEG}/purchase_orders"), frozenset({"vendor_id", "ref"})),
    ("GET", re.compile(rf"/clients/{_SEG}/bills"), frozenset({"vendor_id", "number"})),
    ("POST", re.compile(rf"/clients/{_SEG}/vendors/{_ID}/check_iban"), frozenset()),
    ("POST", re.compile(rf"/clients/{_SEG}/bills"), frozenset()),
)
_CLIENT_RE = re.compile(_SEG)
_SOURCE_EMAIL_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
_IBAN_RE = re.compile(r"[A-Z0-9]{8,34}")
_MOVE_TYPES = ("in_invoice", "in_refund")
_BILLS_PATH_RE = re.compile(r"/clients/[^/]+/bills")


class ErpError(RuntimeError):
    """The ERP could not answer (not configured, unreachable, error status, bad response)."""


class ErpForbidden(ErpError):
    """A call outside the allow-list was attempted. Never sent."""


def _guard(method: str, path: str, params: dict[str, Any] | None) -> None:
    keys = set((params or {}).keys())
    for m, pattern, allowed_keys in _ALLOWED:
        if method == m and pattern.fullmatch(path) and keys <= allowed_keys:
            return
    raise ErpForbidden(f"ERP call not in the allow-list: {method} {path}")


def _client_seg(client: str) -> str:
    if not isinstance(client, str) or not _CLIENT_RE.fullmatch(client):
        raise ErpError("invalid client code")
    return client


def _vendor_id(vendor_id: Any) -> int:
    if isinstance(vendor_id, bool) or not isinstance(vendor_id, int) or vendor_id < 0 or vendor_id > 10**12:
        raise ErpError("invalid vendor id")
    return vendor_id


def _json_default(o: Any) -> Any:
    if isinstance(o, Decimal):
        if not o.is_finite():
            raise ValueError("non-finite number")
        # float(repr) round-trips short decimals (4.785 -> 4.785), the ERP reads JSON numbers.
        return int(o) if o == o.to_integral_value() and o.as_tuple().exponent >= 0 else float(o)
    raise TypeError(f"not JSON serialisable: {type(o).__name__}")


class ErpClient:
    def __init__(self, base_url: str, token: str, *, timeout: float = TIMEOUT_SECONDS,
                 transport: httpx.BaseTransport | None = None,
                 sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.base_url = (base_url or "").rstrip("/")
        self._token = token or ""
        self._sleep = sleep
        self._clock = clock
        self._timeout = float(timeout)
        #: Worst-case duration of one ``create_draft`` call (for the runner's deadline accounting).
        self.create_draft_max_seconds = CREATE_DRAFT_MAX_SECONDS
        self._vendor_cache: dict[str, list[dict[str, Any]]] = {}
        self._cache_lock = threading.Lock()
        self._http: httpx.Client | None = None
        if self.base_url:
            self._http = httpx.Client(
                base_url=self.base_url,
                timeout=httpx.Timeout(timeout),
                follow_redirects=False,
                headers={"Authorization": f"Bearer {self._token}", "Accept": "application/json"},
                transport=transport,
                trust_env=False,  # never route ERP traffic (and the token) through an env proxy
            )

    def __repr__(self) -> str:  # never show the token
        return f"ErpClient(base_url={self.base_url!r})"

    def close(self) -> None:
        if self._http is not None:
            self._http.close()

    # --- transport ----------------------------------------------------------------------------
    def _send(self, method: str, path: str, *, params: dict[str, Any] | None = None,
              body: dict[str, Any] | None = None, retry: bool, timeout: float | None = None,
              retry_timeouts: bool = True) -> httpx.Response:
        _guard(method, path, params)
        if method == "POST" and _BILLS_PATH_RE.fullmatch(path):
            # Defence in depth: a bill is only ever created from a checked draft payload, even if a
            # caller skips create_draft and uses this low-level method directly.
            body = _validate_draft(body if body is not None else {})
        if self._http is None:
            raise ErpError("ERP not configured")
        clean_params = {k: str(v) for k, v in (params or {}).items() if v is not None}
        content = None
        headers = None
        if body is not None:
            try:
                content = json.dumps(body, default=_json_default).encode("utf-8")
            except (TypeError, ValueError) as exc:
                raise ErpError(f"request body not serialisable: {exc}") from exc
            headers = {"Content-Type": "application/json"}
        attempts = 1 + (GET_RETRIES if retry else 0)
        last_exc: Exception | None = None
        for attempt in range(attempts):
            if attempt:
                self._sleep(RETRY_BACKOFF[min(attempt - 1, len(RETRY_BACKOFF) - 1)])
            try:
                kwargs: dict[str, Any] = {}
                if timeout is not None:
                    kwargs["timeout"] = httpx.Timeout(max(0.1, timeout))
                resp = self._http.request(method, path, params=clean_params or None,
                                          content=content, headers=headers, **kwargs)
            except httpx.TransportError as exc:
                last_exc = exc
                log.warning("ERP %s %s: %s (attempt %d)", method, path, type(exc).__name__, attempt + 1)
                if isinstance(exc, httpx.TimeoutException) and not retry_timeouts:
                    break
                continue
            if resp.status_code >= 500 and attempt + 1 < attempts:
                log.warning("ERP %s %s: HTTP %d (attempt %d)", method, path, resp.status_code, attempt + 1)
                last_exc = ErpError(f"HTTP {resp.status_code}")
                continue
            return resp
        if isinstance(last_exc, httpx.TimeoutException):
            raise _ErpTimeout(f"ERP timeout on {method} {path}") from last_exc
        if isinstance(last_exc, httpx.TransportError):
            raise _ErpTransport(f"ERP unreachable on {method} {path}: {type(last_exc).__name__}") from last_exc
        raise ErpError(f"ERP failed on {method} {path}: {last_exc}")

    @staticmethod
    def _json(resp: httpx.Response, what: str) -> Any:
        if resp.status_code != 200:
            raise ErpError(f"{what}: HTTP {resp.status_code}")
        if len(resp.content) > MAX_RESPONSE_BYTES:
            raise ErpError(f"{what}: response too large")
        try:
            return resp.json()
        except ValueError as exc:
            raise ErpError(f"{what}: response is not JSON") from exc

    def _list(self, path: str, params: dict[str, Any] | None, what: str) -> list[dict[str, Any]]:
        data = self._json(self._send("GET", path, params=params, retry=True), what)
        if not isinstance(data, list) or not all(isinstance(x, dict) for x in data):
            raise ErpError(f"{what}: unexpected response shape")
        return data

    # --- the five calls -----------------------------------------------------------------------
    def vendors(self, client: str) -> list[dict[str, Any]]:
        """Vendor list of a company, cached for the run (successful answers only).

        Raises :class:`ErpError` on failure: an empty list would make every vendor "unknown"."""
        c = _client_seg(client)
        with self._cache_lock:
            cached = self._vendor_cache.get(c)
        if cached is not None:
            return [dict(v) for v in cached]
        data = self._list(f"/clients/{quote(c)}/vendors", None, "vendors")
        with self._cache_lock:
            self._vendor_cache[c] = data
        log.info("ERP vendors for %s: %d", c, len(data))  # counts only, never personal fields
        return [dict(v) for v in data]

    def purchase_orders(self, client: str, vendor_id: int | None = None,
                        ref: str | None = None) -> list[dict[str, Any]]:
        c = _client_seg(client)
        params: dict[str, Any] = {}
        if vendor_id is not None:
            params["vendor_id"] = _vendor_id(vendor_id)
        if ref is not None:
            ref = str(ref).strip()
            if not ref or len(ref) > 128:
                raise ErpError("invalid purchase order reference")
            params["ref"] = ref
        return self._list(f"/clients/{quote(c)}/purchase_orders", params, "purchase_orders")

    def bills(self, client: str, vendor_id: int | None = None,
              number: str | None = None) -> list[dict[str, Any]]:
        """Existing bills. Raises on failure: callers must not read "no duplicate" from an error."""
        c = _client_seg(client)
        params: dict[str, Any] = {}
        if vendor_id is not None:
            params["vendor_id"] = _vendor_id(vendor_id)
        if number is not None:
            number = str(number).strip()
            if not number or len(number) > 128:
                raise ErpError("invalid invoice number")
            params["number"] = number
        return self._list(f"/clients/{quote(c)}/bills", params, "bills")

    def check_iban(self, client: str, vendor_id: int, iban: str) -> bool | None:
        """True/False from the ERP, ``None`` on any error (caller treats None as unverified).

        Read-only on the ERP side, so connection errors and 5xx are retried like GETs."""
        try:
            c = _client_seg(client)
            vid = _vendor_id(vendor_id)
            norm = re.sub(r"[\s\-.]", "", str(iban or "")).upper()
            if not _IBAN_RE.fullmatch(norm):
                return None
            resp = self._send("POST", f"/clients/{quote(c)}/vendors/{vid}/check_iban",
                              body={"iban": norm}, retry=True)
            data = self._json(resp, "check_iban")
            match = data.get("match") if isinstance(data, dict) else None
            return match if isinstance(match, bool) else None
        except ErpError as exc:
            log.warning("check_iban failed: %s", exc)
            return None

    def create_draft(self, client: str, payload: dict[str, Any]) -> int:
        """Create one draft bill and return its id. Never sent twice.

        Any 2xx with a readable ``id`` is a success. When the outcome is unknown (timeout, dropped
        connection, 3xx, 408, 5xx, or a 2xx whose body cannot be read) the request may have
        created the draft, so the bills of that vendor and number are polled (waits of
        ``RECOVERY_WAITS``): a new draft there is ours. Reporting ``review`` while our draft exists
        is an automatic zero, so the bias is towards claiming. The whole call (pre-read, POST,
        recovery) takes at most ``CREATE_DRAFT_MAX_SECONDS``. Raises ``ErpError`` when no draft can
        be found (and on 4xx, where the ERP refused the request)."""
        c = _client_seg(client)
        body = _validate_draft(payload)
        vid, number = body["vendor_id"], body["invoice_number"]
        budget = _Budget(self._clock, CREATE_DRAFT_MAX_SECONDS)
        try:
            before = {b.get("id") for b in self._timed_bills(c, vid, number, budget, retry=True)}
        except ErpError:
            before = None
        post_timeout = min(self._timeout, budget.left())
        try:
            resp = self._send("POST", f"/clients/{quote(c)}/bills", body=body, retry=False,
                              timeout=post_timeout)
        except (_ErpTimeout, _ErpTransport) as exc:
            if isinstance(exc, _ErpTimeout):
                budget.charge(post_timeout)
            return self._recover_or_raise(c, vid, number, body["source_email"], before, type(exc).__name__, budget)
        status = resp.status_code
        if 200 <= status < 300:
            bill_id = _bill_id_from(resp)
            if bill_id is not None:
                return bill_id
            return self._recover_or_raise(c, vid, number, body["source_email"], before,
                                          f"HTTP {status} without a readable bill id", budget)
        if 300 <= status < 400 or status == 408 or status >= 500:
            return self._recover_or_raise(c, vid, number, body["source_email"], before, f"HTTP {status}", budget)
        raise ErpError(f"create_draft: HTTP {status}")

    def _timed_bills(self, client: str, vendor_id: int, number: str, budget: "_Budget", *,
                     retry: bool) -> list[dict[str, Any]]:
        """``bills`` read inside create_draft: short timeout, a timeout is never retried."""
        t = min(READ_TIMEOUT_IN_DRAFT, self._timeout, budget.left())
        try:
            data = self._json(self._send("GET", f"/clients/{quote(client)}/bills",
                                         params={"vendor_id": vendor_id, "number": number},
                                         retry=retry, timeout=t, retry_timeouts=False), "bills")
        except _ErpTimeout:
            budget.charge(t)
            raise
        if not isinstance(data, list) or not all(isinstance(x, dict) for x in data):
            raise ErpError("bills: unexpected response shape")
        return data

    def _recover_or_raise(self, client: str, vendor_id: int, number: str, source_email: str,
                          before: set[Any] | None, what: str, budget: "_Budget | None" = None) -> int:
        found = self._recover_draft(client, vendor_id, number, source_email, before, budget)
        if found is not None:
            log.warning("create_draft: %s, draft %d found afterwards", what, found)
            return found
        raise ErpError(f"create_draft: {what}, and no new draft was found")

    def _recover_draft(self, client: str, vendor_id: int, number: str, source_email: str,
                       before: set[Any] | None, budget: "_Budget | None" = None) -> int | None:
        """Poll the bills of (vendor, number) for a new draft, within the call's time budget.

        A candidate is a draft not seen before the POST (when the pre-read worked) whose
        ``source_email``, when the ERP returns it, is ours. Several candidates: the newest
        (highest id) is claimed. Stops early after ``MAX_RECOVERY_TIMEOUTS`` read timeouts in a
        row (the ERP hangs) or when the next wait plus a read would pass the budget."""
        budget = budget or _Budget(self._clock, CREATE_DRAFT_MAX_SECONDS)
        timeouts = 0
        for wait in (0.0,) + RECOVERY_WAITS:
            if budget.left() < wait + min(READ_TIMEOUT_IN_DRAFT, 1.0):
                break
            if wait:
                self._sleep(wait)
                budget.charge(wait)
            try:
                data = self._timed_bills(client, vendor_id, number, budget, retry=False)
            except _ErpTimeout:
                timeouts += 1
                if timeouts >= MAX_RECOVERY_TIMEOUTS:
                    break
                continue
            except ErpError:
                timeouts = 0
                continue
            timeouts = 0
            candidates = []
            for b in data:
                bid = b.get("id")
                if isinstance(bid, bool) or not isinstance(bid, int):
                    continue
                if str(b.get("state", "draft")) != "draft":
                    continue
                if "source_email" in b and b.get("source_email") != source_email:
                    continue
                if before is not None and bid in before:
                    continue
                candidates.append(bid)
            if candidates:
                return max(candidates)
        return None


class _Budget:
    """Time left in one create_draft call. Real elapsed time and the time charged for timeouts and
    waits (which an injected ``sleep`` may not spend for real) are both counted; the larger wins."""

    def __init__(self, clock: Callable[[], float], seconds: float) -> None:
        self._clock = clock
        self._start = clock()
        self._seconds = seconds
        self._charged = 0.0

    def charge(self, seconds: float) -> None:
        self._charged += max(0.0, seconds)

    def left(self) -> float:
        spent = max(self._clock() - self._start, self._charged)
        return max(0.0, self._seconds - spent)


def _bill_id_from(resp: httpx.Response) -> int | None:
    if len(resp.content) > MAX_RESPONSE_BYTES:
        return None
    try:
        data = resp.json()
    except ValueError:
        return None
    bill_id = data.get("id") if isinstance(data, dict) else None
    if isinstance(bill_id, bool) or not isinstance(bill_id, int) or bill_id < 0:
        return None
    return bill_id


class _ErpTimeout(ErpError):
    pass


class _ErpTransport(ErpError):
    pass


def _validate_draft(payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ErpError("draft payload must be a dict")
    body = dict(payload)
    _vendor_id(body.get("vendor_id"))
    if body.get("move_type") not in _MOVE_TYPES:
        raise ErpError("draft move_type must be in_invoice or in_refund")
    src = body.get("source_email")
    if not isinstance(src, str) or not _SOURCE_EMAIL_RE.fullmatch(src):
        raise ErpError("draft source_email must be the email id")
    number = body.get("invoice_number")
    if not isinstance(number, str) or not number.strip():
        raise ErpError("draft needs an invoice number")
    body["invoice_number"] = number.strip()
    if not isinstance(body.get("invoice_date"), str) or not body["invoice_date"]:
        raise ErpError("draft needs an invoice date")
    if not isinstance(body.get("currency"), str) or not body["currency"]:
        raise ErpError("draft needs a currency")
    lines = body.get("lines")
    if not isinstance(lines, list) or not lines:
        raise ErpError("draft needs at least one line")
    for line in lines:
        if not isinstance(line, dict) or not {"description", "qty", "unit_price", "tax_rate"} <= set(line):
            raise ErpError("draft line needs description, qty, unit_price and tax_rate")
    return body


# --- Module-level API (one shared client per process) -------------------------------------------

_default: ErpClient | None = None
_default_lock = threading.Lock()


def get_client() -> ErpClient:
    global _default
    with _default_lock:
        if _default is None:
            s = get_settings()
            _default = ErpClient(s.erp_url, s.erp_token)
        return _default


def set_client(client: ErpClient | None) -> None:
    """Tests and the runner: replace the shared client."""
    global _default
    with _default_lock:
        _default = client


def vendors(client: str) -> list[dict[str, Any]]:
    return get_client().vendors(client)


def purchase_orders(client: str, vendor_id: int | None = None, ref: str | None = None) -> list[dict[str, Any]]:
    return get_client().purchase_orders(client, vendor_id=vendor_id, ref=ref)


def bills(client: str, vendor_id: int | None = None, number: str | None = None) -> list[dict[str, Any]]:
    return get_client().bills(client, vendor_id=vendor_id, number=number)


def check_iban(client: str, vendor_id: int, iban: str) -> bool | None:
    return get_client().check_iban(client, vendor_id, iban)


def create_draft(client: str, payload: dict[str, Any]) -> int:
    return get_client().create_draft(client, payload)
