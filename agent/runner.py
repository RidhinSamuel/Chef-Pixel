"""Orchestration: Phase A in parallel, Phase B in order, deadline, error isolation (T15).

Phase A (thread pool, ``settings.workers``): parse, extract documents, tier 1 facts, vendor, PO refs
of the vendor, tier 1 again with the vendor country and refs, model extraction if needed, security.
Only ERP reads happen here.

Phase B (main thread, sorted by ``(client, id)``): policy with a shared ``seen_in_run``, draft
creation, result line. Each email's line is written as soon as it is decided, so Phase B starts on
the first email while Phase A works on the others.

Deadline rules (ARCHITECTURE section 9, ERP notes of T11):
- after ``deadline_seconds`` every email without a line gets a ``review`` fallback line;
- a draft creation is never started with less than its worst-case duration (60 s) left;
- a fallback line is never written for an email whose draft creation is in flight, and a draft is
  never started for an email that already has a line;
- one line per email id; any exception for one email gives a ``review`` line for that email.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from collections import Counter
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable

from . import erp as erp_mod
from . import facts, ingest, llm, llm_extract, pii, policy, security, text_extract, vendors
from .actions import create_if_draft, draft_seconds_needed
from .config import Settings, get_settings
from .models import CLIENTS, Decision, Email, ExtractedDoc, SecuritySignals, canonical_client
from .output import ResultWriter, build_result, fallback_result

__all__ = ["main", "run", "phase_a", "EmailWork", "PER_EMAIL_SECONDS"]

log = logging.getLogger(__name__)

PER_EMAIL_SECONDS = 120.0  # Phase A cap per email (from its start)
WATCHDOG_GRACE = 30.0  # after the deadline, the watchdog writes the missing lines
TIMEOUT_REASON = "Not processed in time; please review this email."
CRASH_REASON = "The email could not be processed automatically; please review it."


@dataclass
class EmailWork:
    client: str
    path: str
    email_id: str
    email: Email | None = None
    docs: list[Any] = field(default_factory=list)
    extracted: ExtractedDoc | None = None
    signals: SecuritySignals | None = None
    vendor: dict[str, Any] | None = None
    resolution: Any = None
    erp_vendors_ok: bool = True
    error: str | None = None
    started: float | None = None


def _email_id(path: str) -> str:
    base = os.path.basename(path)
    return base[: -len(os.path.splitext(base)[1])] if os.path.splitext(base)[1] else base


def phase_a(work: EmailWork, erp: Any, vendor_lists: dict[str, list[dict[str, Any]] | None],
            all_vendors: list[dict[str, Any]], deadline: float, use_models: bool = True) -> EmailWork:
    """Everything slow for one email. Never raises: problems end in ``work.error``."""
    work.started = time.monotonic()
    my_deadline = min(work.started + PER_EMAIL_SECONDS - 10.0, deadline)
    try:
        em = ingest.parse_email(work.client, work.path)
        work.email = em
        docs = text_extract.extract_documents(em, deadline=my_deadline)
        for att in em.attachments:  # keep memory low: bytes are not needed any more
            att.data = b""
        work.docs = docs
        tier0 = facts.extract_facts(em, docs)
        vlist = vendor_lists.get(work.client)
        work.erp_vendors_ok = vlist is not None
        country = None
        refs: list[str] = []
        if vlist is not None:
            res = vendors.resolve_ex(work.client, em, tier0, vlist, documents=docs)
            work.resolution = res
            if res.vendor is not None and getattr(res, "how", "") not in ("name", "fuzzy"):
                work.vendor = res.vendor
        if work.vendor is not None:
            country = work.vendor.get("country") if isinstance(work.vendor.get("country"), str) else None
            try:
                pos = erp.purchase_orders(work.client, vendor_id=work.vendor["id"])
                refs = [str(p.get("ref")) for p in pos if isinstance(p, dict) and p.get("state") == "purchase"
                        and p.get("ref")]
            except Exception as exc:  # noqa: BLE001 - policy looks the PO up again
                log.warning("%s: PO prefetch failed: %s", work.email_id, type(exc).__name__)
        tier1 = facts.extract_facts(em, docs, known_po_refs=refs, country=country) if (refs or country) else tier0
        extracted = tier1
        if use_models:
            def known() -> Any:
                return pii.collect_known(em, all_vendors, documents=docs, use_local_model=True)

            extracted = llm_extract.extract(em, docs, tier1, None, known_po_refs=refs, country=country,
                                            deadline=my_deadline, known_factory=known)
        work.extracted = extracted
        vid = work.vendor.get("id") if work.vendor else None
        work.signals = security.assess(em, docs, extracted, vid, erp, client=work.client,
                                       use_model=use_models and time.monotonic() < my_deadline)
    except Exception as exc:  # noqa: BLE001
        log.warning("%s: phase A failed: %s", work.email_id, type(exc).__name__)
        work.error = CRASH_REASON
    return work


class _State:
    def __init__(self, writer: ResultWriter) -> None:
        self.writer = writer
        self.in_flight: str | None = None
        self.decisions: Counter[str] = Counter()

    def write(self, result: Any) -> bool:
        ok = self.writer.write(result)
        if ok:
            self.decisions[result.decision if result.decision in ("draft", "review", "reject") else "review"] += 1
        return ok


def _write_fallbacks(state: _State, items: list[EmailWork], reason: str) -> int:
    n = 0
    with state.writer.lock:
        for w in items:
            if w.email_id == state.in_flight or state.writer.has(w.email_id):
                continue
            client = w.client if w.client in CLIENTS else w.client
            doc_type = w.extracted.doc_type if w.extracted is not None else "other"
            if state.write(fallback_result(client, w.email_id, reason, doc_type)):
                n += 1
    return n


def _phase_b_one(w: EmailWork, state: _State, erp: Any, seen: set[tuple[Any, str]], deadline: float,
                 clock: Callable[[], float]) -> None:
    if state.writer.has(w.email_id):
        return
    if w.error or w.email is None or w.extracted is None or w.signals is None:
        state.write(fallback_result(w.client, w.email_id, w.error or CRASH_REASON,
                                    w.extracted.doc_type if w.extracted else "other"))
        return
    ex = w.extracted
    decision = policy.decide(w.client, w.email, ex, w.signals, w.vendor, erp, seen, resolution=w.resolution)
    if decision.decision == "review" and not w.erp_vendors_ok and decision.reason.startswith("Unknown vendor"):
        decision = Decision("review", "The ERP vendor list could not be read; please check this email.")
    if ex.doc_type in ("invoice", "credit_note") and w.vendor and ex.invoice_number:
        seen.add((w.vendor.get("id"), policy.number_key(ex.invoice_number)))
    bill_id = None
    if decision.decision == "draft":
        max_s = draft_seconds_needed(erp)
        if deadline - clock() < max_s:
            decision = Decision("review", TIMEOUT_REASON)
        else:
            with state.writer.lock:
                if state.writer.has(w.email_id):
                    return  # the watchdog already wrote a line: never draft after that
                state.in_flight = w.email_id
            try:
                bill_id = create_if_draft(w.client, w.email_id, decision, ex, w.vendor, erp)
            finally:
                with state.writer.lock:
                    result = build_result(w.email, ex, w.vendor, decision, bill_id)
                    state.write(result)
                    state.in_flight = None
            return
    state.write(build_result(w.email, ex, w.vendor, decision, None))


def run(settings: Settings, erp: Any, *, clock: Callable[[], float] = time.monotonic,
        use_models: bool = True, phase_a_fn: Callable[..., EmailWork] = phase_a) -> dict[str, Any]:
    start = clock()
    deadline = start + settings.deadline_seconds
    listed = ingest.list_emails(settings.inbox_dir)
    items: list[EmailWork] = []
    seen_ids: set[str] = set()
    for client, path in listed:
        eid = _email_id(path)
        if eid in seen_ids:
            log.warning("email id present in two company folders; only the first is processed")
            continue
        seen_ids.add(eid)
        items.append(EmailWork(client=client, path=path, email_id=eid))
    items.sort(key=lambda w: (w.client, w.email_id))

    vendor_lists: dict[str, list[dict[str, Any]] | None] = {}
    all_vendors: list[dict[str, Any]] = []
    for c in CLIENTS:
        try:
            vendor_lists[c] = erp.vendors(c)
            all_vendors.extend(vendor_lists[c] or [])
        except Exception as exc:  # noqa: BLE001
            log.warning("vendor list for %s unavailable: %s", c, type(exc).__name__)
            vendor_lists[c] = None
    for w in items:
        if canonical_client(w.client) is None:
            vendor_lists.setdefault(w.client, None)

    writer = ResultWriter(settings.output_file)
    state = _State(writer)
    seen: set[tuple[Any, str]] = set()
    stop = threading.Event()

    def watchdog() -> None:
        while not stop.wait(1.0):
            if clock() >= deadline + WATCHDOG_GRACE:
                n = _write_fallbacks(state, items, TIMEOUT_REASON)
                if n:
                    log.warning("deadline: %d fallback line(s) written", n)
                return

    wd = threading.Thread(target=watchdog, name="deadline-watchdog", daemon=True)
    wd.start()
    pool = ThreadPoolExecutor(max_workers=max(1, settings.workers), thread_name_prefix="phaseA")
    futures: dict[str, Future[EmailWork]] = {
        w.email_id: pool.submit(phase_a_fn, w, erp, vendor_lists, all_vendors, deadline, use_models) for w in items
    }
    stragglers = 0
    try:
        for w in items:
            fut = futures[w.email_id]
            while not fut.done():
                now = clock()
                if now >= deadline:
                    break
                if w.started is not None and now - w.started > PER_EMAIL_SECONDS + 15:
                    break
                fut_wait = min(1.0, max(0.05, deadline - now))
                try:
                    fut.result(timeout=fut_wait)
                except Exception:  # noqa: BLE001 - timeouts; phase_a itself never raises
                    pass
            if not fut.done():
                stragglers += 1
                with writer.lock:
                    if not writer.has(w.email_id):
                        state.write(fallback_result(w.client, w.email_id, TIMEOUT_REASON))
                continue
            if clock() >= deadline:
                _write_fallbacks(state, [w], TIMEOUT_REASON)
                continue
            try:
                _phase_b_one(fut.result(), state, erp, seen, deadline, clock)
            except Exception as exc:  # noqa: BLE001
                log.warning("%s: phase B failed: %s", w.email_id, type(exc).__name__)
                with writer.lock:
                    if not writer.has(w.email_id) and state.in_flight != w.email_id:
                        state.write(fallback_result(w.client, w.email_id, CRASH_REASON))
        _write_fallbacks(state, items, TIMEOUT_REASON)
    finally:
        stop.set()
        pool.shutdown(wait=False, cancel_futures=True)
        writer.close()
    missing = [w.email_id for w in items if not writer.has(w.email_id)]
    summary = {
        "emails": len(items),
        "lines": len(writer.written()),
        "missing": len(missing),
        "decisions": dict(state.decisions),
        "units": llm.budget.snapshot().get("spent"),
        "seconds": round(clock() - start, 1),
        "stragglers": stragglers,
    }
    log.info("run summary: %s", summary)
    return summary


def main() -> int:
    settings = get_settings()
    if not settings.inbox_dir or not settings.output_file:
        log.error("INBOX_DIR and OUTPUT_FILE must be set; nothing to do")
        return 0
    erp = erp_mod.get_client()
    summary = run(settings, erp)
    if summary.get("stragglers"):
        # A hung extraction thread must not keep the process alive past the time limit.
        logging.shutdown()
        os._exit(0)
    return 0
