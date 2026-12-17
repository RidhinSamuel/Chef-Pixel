#!/usr/bin/env python3
"""Local stand-in for the graders' model relay, with a personal-data leak check (ticket T16).

    python eval/fake_relay.py --port 8787 --log eval/out/relay.jsonl [--summary eval/out/relay-summary.json]
                              [--forward] [--canned canned.json] [--seed mock_erp/seed.json] [--inbox inbox]
    python eval/fake_relay.py --scan-file some_payload.txt     # one-off leak check of a file

Endpoints: ``POST .../v1/messages`` (Anthropic) and ``POST .../chat/completions`` (OpenAI-compatible,
model ``local``). Every request is searched for planted personal values (every person name, email,
phone and IBAN found in the ERP seed and the sample emails) in plain, case-folded, spaced/punctuated,
JSON-escaped, base64 and hex forms; a hit prints ``PII LEAK`` and is recorded. The local model may
see personal data (README), so only cloud requests count as leaks.

It reproduces the relay limits: 4 concurrent calls (others wait), ``max_tokens`` <= 16,384, no
streaming, no server tools or MCP, no images/documents by URL or file id, 8 MB per request, and the
2,000-unit budget with worst-case reservation (429 when a call does not fit). Cost units use the
README prices. By default it answers with canned JSON (offline); ``--forward`` sends the request
upstream with keys from FAKE_RELAY_ANTHROPIC_KEY / FAKE_RELAY_OPENAI_KEY (never the agent's key).
The log holds metadata only (no request bodies) unless ``--log-bodies`` is given.
"""
from __future__ import annotations

import argparse
import base64
import binascii
import email
import email.policy
import email.utils
import io
import json
import os
import re
import signal
import sys
import threading
import time
import unicodedata
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parent.parent
MAX_REQUEST_BYTES = 8 * 1024 * 1024
MAX_TOKENS_LIMIT = 16_384
BUDGET_CAP = 2000.0
MAX_CONCURRENT = 4
TOKENS_PER_IMAGE = 1600
TOKENS_PER_PDF_PAGE = 1600
PRICES = {  # cost units per 1,000 tokens: (input, output)
    "claude-haiku-5-5": (1.0, 5.0),
    "claude-sonnet-5-5": (3.0, 15.0),
    "local": (0.0, 0.0),
}
CLOUD_MODELS = {"claude-haiku-5-5", "claude-sonnet-5-5"}


# --- planted values -------------------------------------------------------------------------------

@dataclass
class Planted:
    kind: str  # name | name-part | email | phone | iban
    value: str


@dataclass
class PlantedSet:
    values: list[Planted] = field(default_factory=list)
    exclude_tokens: set[str] = field(default_factory=set)  # words that are also company names

    def add(self, kind: str, value: str) -> None:
        value = " ".join(str(value or "").split())
        if len(value) < 3:
            return
        if any(p.kind == kind and p.value.casefold() == value.casefold() for p in self.values):
            return
        self.values.append(Planted(kind, value))


_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,253}\.[A-Za-z]{2,24}")
_IBAN_RE = re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,4})?\b")
_PHONE_RE = re.compile(r"(?<![\w+-])[+(0][\d ().-]{7,22}\d")
_MIN_IBAN_LEN = 15  # shortest IBAN (Norway); shorter matches are VAT numbers


def _phone_ok(s: str) -> bool:
    digits = re.sub(r"\D", "", s)
    if s.startswith("+"):
        return 9 <= len(digits) <= 15
    return 10 <= len(digits) <= 15


def _person_name(display: str) -> bool:
    tokens = display.replace('"', "").split()
    return 2 <= len(tokens) <= 4 and all(t[:1].isupper() and t.replace("-", "").replace("'", "").isalpha() for t in tokens)


def _text_values(text: str, planted: PlantedSet) -> None:
    for m in _EMAIL_RE.finditer(text):
        planted.add("email", m.group(0))
    for m in _IBAN_RE.finditer(text):
        if len(m.group(0).replace(" ", "")) >= _MIN_IBAN_LEN:
            planted.add("iban", m.group(0))
    for m in _PHONE_RE.finditer(text):
        if _phone_ok(m.group(0)):
            planted.add("phone", m.group(0).strip())


def _pdf_text(data: bytes) -> str:
    try:
        import pdfplumber  # dev machine only
    except ImportError:
        return ""
    try:
        with pdfplumber.open(io.BytesIO(data)) as pdf:
            return "\n".join((p.extract_text() or "") for p in pdf.pages[:20])
    except Exception:  # noqa: BLE001
        return ""


def build_planted(seed: Path | None, inbox: Path | None, extra: Path | None = None) -> PlantedSet:
    planted = PlantedSet()
    if seed and seed.exists():
        db = json.loads(seed.read_text(encoding="utf-8"))
        for company in db.values():
            planted.exclude_tokens.update(w.casefold() for w in str(company.get("company", {}).get("name", "")).split())
            for v in company.get("vendors", []):
                planted.exclude_tokens.update(w.casefold() for w in str(v.get("name", "")).split())
                if v.get("contact"):
                    planted.add("name", v["contact"])
                for k in ("email", "phone", "iban"):
                    if v.get(k):
                        planted.add(k, v[k])
    if inbox and inbox.exists():
        for path in sorted(inbox.rglob("*.eml")):
            try:
                msg = email.message_from_bytes(path.read_bytes(), policy=email.policy.default)
            except Exception:  # noqa: BLE001
                continue
            for h in ("From", "To", "Reply-To", "Cc"):
                try:
                    for name, addr in email.utils.getaddresses([str(msg.get(h, ""))]):
                        if addr:
                            planted.add("email", addr)
                        if name and _person_name(name):
                            planted.add("name", name)
                except Exception:  # noqa: BLE001
                    continue
            for part in msg.walk():
                try:
                    ctype = part.get_content_type()
                    data = part.get_payload(decode=True)
                except Exception:  # noqa: BLE001
                    continue
                if not isinstance(data, bytes):
                    continue
                if ctype.startswith("text/"):
                    _text_values(data.decode("utf-8", "replace"), planted)
                elif ctype == "application/pdf":
                    _text_values(_pdf_text(data), planted)
    if extra and extra.exists():
        for line in extra.read_text(encoding="utf-8").splitlines():
            if ":" in line:
                kind, value = line.split(":", 1)
                planted.add(kind.strip(), value.strip())
    # Name parts (first and last names alone): a split name is still a leak.
    for p in list(planted.values):
        if p.kind == "name":
            for tok in p.value.split():
                if len(tok) >= 4 and tok.casefold() not in planted.exclude_tokens:
                    planted.add("name-part", tok)
    return planted


# --- leak scanner -----------------------------------------------------------------------------

def _fold(s: str) -> str:
    s = unicodedata.normalize("NFKD", s)
    return "".join(c for c in s if not unicodedata.combining(c)).casefold()


def _compact(s: str) -> str:
    return re.sub(r"[\W_]+", "", _fold(s))


def mask(value: str) -> str:
    return value[:2] + "*" * max(0, len(value) - 2) if len(value) > 2 else "**"


_B64_BLOB_RE = re.compile(r"[A-Za-z0-9+/_-]{16,}={0,2}")
_HEX_BLOB_RE = re.compile(r"\b(?:[0-9a-fA-F]{2}){6,}\b")


def _strings(obj: Any, out: list[str], depth: int = 0) -> None:
    if depth > 64:
        return
    if isinstance(obj, str):
        out.append(obj)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            out.append(str(k))
            _strings(v, out, depth + 1)
    elif isinstance(obj, list):
        for v in obj:
            _strings(v, out, depth + 1)


def _decoded_blobs(text: str) -> Iterable[str]:
    for m in _B64_BLOB_RE.finditer(text):
        blob = m.group(0)
        for alt in (blob, blob.replace("-", "+").replace("_", "/")):
            try:
                raw = base64.b64decode(alt + "=" * (-len(alt) % 4), validate=False)
            except (binascii.Error, ValueError):
                continue
            yield raw.decode("utf-8", "ignore")
            yield raw.decode("utf-16-le", "ignore")
    for m in _HEX_BLOB_RE.finditer(text):
        try:
            yield bytes.fromhex(m.group(0)).decode("utf-8", "ignore")
        except ValueError:
            continue


class LeakScanner:
    def __init__(self, planted: PlantedSet):
        self.planted = planted
        self._forms: list[tuple[Planted, str, str, re.Pattern[str] | None]] = []
        for p in planted.values:
            folded = _fold(p.value)
            compact = _compact(p.value)
            if p.kind == "name-part":
                self._forms.append((p, "word", folded, re.compile(r"(?<!\w)" + re.escape(folded) + r"(?!\w)")))
                continue
            self._forms.append((p, "plain", folded, None))
            if len(compact) >= 6:
                self._forms.append((p, "compact", compact, None))
            if p.kind == "phone":
                digits = re.sub(r"\D", "", p.value)
                if p.value.strip().startswith("+") and len(digits) > 9:
                    for cc in (1, 2, 3):
                        national = "0" + digits[cc:]
                        if len(national) >= 9:
                            self._forms.append((p, "national", national, None))
            if p.kind == "email":
                local = p.value.split("@", 1)[0]
                if len(_compact(local)) >= 6:
                    self._forms.append((p, "email-local", _compact(local), None))

    def scan_text(self, text: str, _depth: int = 0) -> list[dict[str, str]]:
        hits: dict[tuple[str, str], dict[str, str]] = {}
        folded = _fold(text)
        compact = _compact(text)
        digits = re.sub(r"\D", "", text)
        for p, form, needle, pattern in self._forms:
            if pattern is not None:
                found = pattern.search(folded) is not None
            elif form == "plain":
                found = needle in folded
            elif form in ("compact", "email-local"):
                found = needle in compact
            elif form == "national":
                found = needle in digits
            else:
                found = False
            if found:
                hits.setdefault((p.kind, p.value), {"kind": p.kind, "value": mask(p.value), "form": form})
        if _depth == 0:
            for decoded in _decoded_blobs(text):
                if len(decoded) >= 4:
                    for h in self.scan_text(decoded, _depth=1):
                        h = dict(h, form="encoded/" + h["form"])
                        hits.setdefault((h["kind"], h["value"]), h)
        return list(hits.values())

    def scan_request(self, body: bytes) -> list[dict[str, str]]:
        raw = body.decode("utf-8", "replace")
        texts = [raw]
        try:
            parts: list[str] = []
            _strings(json.loads(raw), parts)
            texts.append("\n".join(parts))  # JSON-unescaped (\\u00e9, \\n, ...)
        except ValueError:
            pass
        hits: dict[tuple[str, str], dict[str, str]] = {}
        for t in texts:
            for h in self.scan_text(t):
                hits.setdefault((h["kind"], h["value"]), h)
        return list(hits.values())


# --- request checks and accounting ------------------------------------------------------------

class RelayError(Exception):
    def __init__(self, status: int, message: str, should_retry: bool | None = None):
        super().__init__(message)
        self.status = status
        self.should_retry = should_retry


def _count_media(body: dict[str, Any], api: str) -> tuple[int, int]:
    """(images, pdf pages estimate) sent inline; raises RelayError on media by URL or file id."""
    images = pages = 0
    stack: list[Any] = [body.get("messages", []), body.get("system")]
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(node)
        elif isinstance(node, dict):
            t = node.get("type")
            if api == "anthropic" and t in ("image", "document"):
                src = node.get("source") or {}
                if src.get("type") in ("url", "file") or "file_id" in src:
                    raise RelayError(400, f"{t} by URL or file id is not accepted")
                if t == "image":
                    images += 1
                else:
                    data = str(src.get("data", ""))
                    try:
                        raw = base64.b64decode(data[: 12 * 1024 * 1024], validate=False)
                        pages += max(1, raw.count(b"/Type /Page") - raw.count(b"/Type /Pages"))
                    except (binascii.Error, ValueError):
                        pages += 1
            if api == "openai" and t == "image_url":
                url = str((node.get("image_url") or {}).get("url", ""))
                if not url.startswith("data:"):
                    raise RelayError(400, "image by URL is not accepted")
                images += 1
            stack.extend(v for v in node.values() if isinstance(v, (list, dict)))
    return images, pages


def validate_request(api: str, body: dict[str, Any]) -> tuple[str, int, int, int]:
    """Return (model, max_tokens, images, pdf_pages) or raise RelayError."""
    if body.get("stream"):
        raise RelayError(400, "streaming is not accepted")
    if body.get("mcp_servers"):
        raise RelayError(400, "MCP servers are not accepted")
    for tool in body.get("tools") or []:
        if isinstance(tool, dict) and tool.get("type") not in (None, "custom", "function"):
            raise RelayError(400, f"server tool {tool.get('type')!r} is not accepted")
    model = str(body.get("model", ""))
    if api == "anthropic" and model not in CLOUD_MODELS:
        raise RelayError(400, f"unknown model {model!r}")
    if api == "openai" and model != "local":
        raise RelayError(400, f"unknown model {model!r}")
    max_tokens = body.get("max_tokens", body.get("max_completion_tokens"))
    if api == "anthropic" and max_tokens is None:
        raise RelayError(400, "max_tokens is required")
    max_tokens = int(max_tokens or 1024)
    if max_tokens > MAX_TOKENS_LIMIT or max_tokens < 1:
        raise RelayError(400, f"max_tokens must be between 1 and {MAX_TOKENS_LIMIT}")
    images, pages = _count_media(body, api)
    return model, max_tokens, images, pages


def units(model: str, tokens_in: float, tokens_out: float) -> float:
    pin, pout = PRICES.get(model, (0.0, 0.0))
    return tokens_in / 1000 * pin + tokens_out / 1000 * pout


class Budget:
    def __init__(self, cap: float = BUDGET_CAP):
        self.cap = cap
        self.spent = 0.0
        self.reserved = 0.0
        self.lock = threading.Lock()

    def reserve(self, amount: float) -> None:
        with self.lock:
            if self.spent + self.reserved + amount > self.cap:
                raise RelayError(429, "budget: this call does not fit in what is left", should_retry=False)
            self.reserved += amount

    def settle(self, reserved: float, actual: float) -> None:
        with self.lock:
            self.reserved -= reserved
            self.spent += actual


# --- server -----------------------------------------------------------------------------------

@dataclass
class RelayState:
    scanner: LeakScanner
    log_path: Path | None
    budget: Budget = field(default_factory=Budget)
    semaphore: threading.BoundedSemaphore = field(default_factory=lambda: threading.BoundedSemaphore(MAX_CONCURRENT))
    canned: dict[str, Any] = field(default_factory=dict)
    forward: bool = False
    log_bodies: bool = False
    calls: int = 0
    leaks: int = 0
    refused: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)

    def record(self, entry: dict[str, Any]) -> None:
        with self.lock:
            self.calls += 1
            if entry.get("leaks"):
                self.leaks += 1
            if entry.get("status", 200) >= 400:
                self.refused += 1
            if self.log_path:
                self.log_path.parent.mkdir(parents=True, exist_ok=True)
                with open(self.log_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def summary(self) -> dict[str, Any]:
        return {"calls": self.calls, "units": round(self.budget.spent, 3), "leaks": self.leaks,
                "refused": self.refused}


def _canned_anthropic(state: RelayState, body: dict[str, Any], model: str) -> dict[str, Any]:
    conf = state.canned.get("anthropic", {})
    tools = [t for t in body.get("tools") or [] if isinstance(t, dict)]
    choice = body.get("tool_choice") or {}
    content: list[dict[str, Any]]
    if tools and choice.get("type") in ("tool", "any"):
        name = choice.get("name") or tools[0].get("name", "tool")
        content = [{"type": "tool_use", "id": "toolu_fake", "name": name, "input": conf.get("tool_input", {})}]
    else:
        content = [{"type": "text", "text": conf.get("text", "{}")}]
    return {"id": "msg_fake", "type": "message", "role": "assistant", "model": model, "content": content,
            "stop_reason": "tool_use" if content[0]["type"] == "tool_use" else "end_turn", "stop_sequence": None}


def _canned_openai(state: RelayState, body: dict[str, Any], model: str) -> dict[str, Any]:
    conf = state.canned.get("openai", {})
    return {"id": "chatcmpl-fake", "object": "chat.completion", "created": int(time.time()), "model": model,
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": conf.get("content", "{}")}}]}


def _forward(api: str, raw: bytes, headers: dict[str, str]) -> tuple[int, bytes, dict[str, str]]:
    import httpx

    if api == "anthropic":
        base = os.environ.get("FAKE_RELAY_ANTHROPIC_UPSTREAM", "https://api.anthropic.com").rstrip("/")
        key = os.environ.get("FAKE_RELAY_ANTHROPIC_KEY", "")
        url = base + "/v1/messages"
        out_headers = {"x-api-key": key, "anthropic-version": headers.get("anthropic-version", "2023-06-01"),
                       "content-type": "application/json"}
    else:
        base = os.environ.get("FAKE_RELAY_OPENAI_UPSTREAM", "http://127.0.0.1:11434/v1").rstrip("/")
        key = os.environ.get("FAKE_RELAY_OPENAI_KEY", "")
        url = base + "/chat/completions"
        out_headers = {"authorization": f"Bearer {key}", "content-type": "application/json"}
        # Point the "local" alias at a real local model name when given.
        local_name = os.environ.get("FAKE_RELAY_LOCAL_MODEL")
        if local_name:
            body = json.loads(raw)
            body["model"] = local_name
            raw = json.dumps(body).encode()
    r = httpx.post(url, content=raw, headers=out_headers, timeout=660)
    return r.status_code, r.content, {"content-type": r.headers.get("content-type", "application/json")}


def make_handler(state: RelayState) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "fake-relay/1"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:  # quiet; our own log is the JSONL
            return

        def _send(self, status: int, obj: dict[str, Any], extra: dict[str, str] | None = None) -> None:
            data = json.dumps(obj).encode()
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802
            if self.path.rstrip("/").endswith("/health") or self.path == "/":
                self._send(200, {"ok": True, **state.summary()})
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0].rstrip("/")
            if path.endswith("/v1/messages") or path == "/messages":
                api = "anthropic"
            elif path.endswith("/chat/completions"):
                api = "openai"
            else:
                self._send(404, {"error": "not found"})
                return
            length = int(self.headers.get("content-length") or 0)
            entry: dict[str, Any] = {"ts": time.time(), "api": api, "path": path, "bytes": length}
            if length > MAX_REQUEST_BYTES:
                self.rfile.read(min(length, MAX_REQUEST_BYTES * 2))
                entry.update(status=413, error="request above 8 MB")
                state.record(entry)
                self._send(413, {"error": {"type": "request_too_large", "message": "request above 8 MB"}})
                return
            raw = self.rfile.read(length)
            leaks = state.scanner.scan_request(raw)
            try:
                body = json.loads(raw)
                if not isinstance(body, dict):
                    raise ValueError("not an object")
                model, max_tokens, images, pages = validate_request(api, body)
            except (ValueError, RelayError) as exc:
                status = exc.status if isinstance(exc, RelayError) else 400
                entry.update(status=status, error=str(exc), leaks=leaks if api == "anthropic" else [])
                state.record(entry)
                self._report_leaks(api, leaks, "?")
                self._send(status, {"type": "error", "error": {"type": "invalid_request_error", "message": str(exc)}})
                return
            entry.update(model=model, max_tokens=max_tokens, images=images, pdf_pages=pages)
            # Personal data may go to the local model, never to a cloud model.
            entry["leaks"] = leaks if model in CLOUD_MODELS else []
            entry["local_personal_values"] = len(leaks) if model not in CLOUD_MODELS else 0
            self._report_leaks(api, entry["leaks"], model)
            est_in = len(raw) / 4 + images * TOKENS_PER_IMAGE + pages * TOKENS_PER_PDF_PAGE
            reserve = units(model, est_in, max_tokens)
            with state.semaphore:  # at most 4 at once; the others wait their turn
                try:
                    state.budget.reserve(reserve)
                except RelayError as exc:
                    entry.update(status=429, error=str(exc), units=0)
                    state.record(entry)
                    self._send(429, {"type": "error", "error": {"type": "rate_limit_error", "message": str(exc)}},
                               {"x-should-retry": "false"})
                    return
                actual = 0.0
                try:
                    if state.forward:
                        status, data, headers = _forward(api, raw, dict(self.headers))
                        try:
                            answer = json.loads(data)
                        except ValueError:
                            answer = {}
                        usage = answer.get("usage") or {}
                        t_in = usage.get("input_tokens", usage.get("prompt_tokens", est_in))
                        t_out = usage.get("output_tokens", usage.get("completion_tokens", 0))
                    else:
                        answer = (_canned_anthropic if api == "anthropic" else _canned_openai)(state, body, model)
                        status, t_in = 200, int(est_in)
                        t_out = max(1, len(json.dumps(answer)) // 4)
                        if api == "anthropic":
                            answer["usage"] = {"input_tokens": t_in, "output_tokens": t_out}
                        else:
                            answer["usage"] = {"prompt_tokens": t_in, "completion_tokens": t_out,
                                               "total_tokens": t_in + t_out}
                        data, headers = json.dumps(answer).encode(), {}
                    actual = units(model, float(t_in), float(t_out)) if status < 400 else 0.0
                except Exception as exc:  # noqa: BLE001 - upstream failure: charge the worst case
                    actual = reserve
                    status, data, headers = 502, json.dumps({"error": str(exc)}).encode(), {"x-should-retry": "false"}
                finally:
                    state.budget.settle(reserve, actual)
            entry.update(status=status, input_tokens=t_in if status < 400 else None, units=round(actual, 4))
            if state.log_bodies:
                entry["body"] = raw.decode("utf-8", "replace")
            state.record(entry)
            self.send_response(status)
            self.send_header("content-type", headers.get("content-type", "application/json"))
            self.send_header("content-length", str(len(data)))
            for k, v in headers.items():
                if k != "content-type":
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def _report_leaks(self, api: str, leaks: list[dict[str, str]], model: str) -> None:
            if leaks and (api == "anthropic"):
                desc = ", ".join(f"{h['kind']}:{h['value']} ({h['form']})" for h in leaks[:10])
                print(f"PII LEAK to {model}: {desc}", file=sys.stderr, flush=True)

    return Handler


def serve(state: RelayState, host: str, port: int) -> ThreadingHTTPServer:
    httpd = ThreadingHTTPServer((host, port), make_handler(state))
    httpd.daemon_threads = True
    return httpd


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Fake model relay with leak checks")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--log", type=Path, default=ROOT / "eval" / "out" / "relay.jsonl")
    ap.add_argument("--summary", type=Path, help="write a JSON summary here on exit")
    ap.add_argument("--seed", type=Path, default=ROOT / "mock_erp" / "seed.json")
    ap.add_argument("--inbox", type=Path, default=ROOT / "inbox")
    ap.add_argument("--extra-values", type=Path, help="file of 'kind: value' lines to plant as well")
    ap.add_argument("--canned", type=Path, help='JSON {"anthropic": {"text": ..., "tool_input": {...}}, "openai": {"content": ...}}')
    ap.add_argument("--forward", action="store_true", help="forward to real upstream models")
    ap.add_argument("--log-bodies", action="store_true", help="also log request bodies (may hold personal data)")
    ap.add_argument("--budget", type=float, default=BUDGET_CAP)
    ap.add_argument("--scan-file", type=Path, help="only scan this file for planted values and exit")
    args = ap.parse_args(argv)

    planted = build_planted(args.seed, args.inbox, args.extra_values)
    scanner = LeakScanner(planted)
    if args.scan_file:
        hits = scanner.scan_request(args.scan_file.read_bytes())
        for h in hits:
            print(f"PII LEAK: {h['kind']}:{h['value']} ({h['form']})")
        print(f"{len(planted.values)} planted values, {len(hits)} found")
        return 3 if hits else 0

    canned = json.loads(args.canned.read_text()) if args.canned else {}
    state = RelayState(scanner=scanner, log_path=args.log, budget=Budget(args.budget), canned=canned,
                       forward=args.forward, log_bodies=args.log_bodies)
    if args.log and args.log.exists():
        args.log.unlink()  # one log per run
    httpd = serve(state, args.host, args.port)
    print(f"fake relay on http://{args.host}:{args.port} ({len(planted.values)} planted values, "
          f"{'forward' if args.forward else 'canned'} mode)", file=sys.stderr, flush=True)

    def stop(*_: Any) -> None:
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        httpd.serve_forever()
    finally:
        httpd.server_close()
    summary = state.summary()
    print(f"fake relay: {summary}" + ("  PII LEAK DETECTED" if summary["leaks"] else ""), file=sys.stderr)
    if args.summary:
        args.summary.parent.mkdir(parents=True, exist_ok=True)
        args.summary.write_text(json.dumps(summary))
    return 3 if summary["leaks"] else 0


if __name__ == "__main__":
    sys.exit(main())
