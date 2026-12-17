"""Tester review, phase 2: T08 model layer (no real model is called; httpx.MockTransport)."""
from __future__ import annotations

import threading

import httpx
import pytest

from tests.review._util import ROOT  # noqa: F401

from agent import llm  # noqa: E402
from agent.config import load_settings  # noqa: E402

SCHEMA = {"type": "object", "properties": {"invoice_number": {"type": ["string", "null"]}},
          "required": ["invoice_number"]}
ANTHROPIC_ENV = {"ANTHROPIC_API_KEY": "sk-test", "ANTHROPIC_BASE_URL": "http://relay.test"}


def _client(handler, budget=None):
    b = budget or llm.Budget()
    c = llm.ModelClient(load_settings(ANTHROPIC_ENV), transport=httpx.MockTransport(handler),
                        sleep=lambda s: None, budget_tracker=b, semaphore=threading.BoundedSemaphore(4))
    return c, b


@pytest.mark.parametrize("answer", [b"<html>gateway</html>", b"{\"truncated\": ", b"\x00\xff" * 10])
def test_answered_but_unreadable_200_is_charged_its_worst_case(answer):
    # The relay forwarded and the provider billed the call; the answer cannot be read, so no usage
    # is known. Every other "sent, usage unknown" path charges the reservation; this one charges 0.
    c, b = _client(lambda r: httpx.Response(200, content=answer, headers={"content-type": "application/json"}))
    assert c.cloud_json("fast", "Extract.", "Facture F1", SCHEMA, max_tokens=1000, known_pii=set()) is None
    snap = b.snapshot()
    assert snap["reserved"] == 0
    assert snap["spent"] >= 5.0, snap  # 1000 output tokens at Haiku prices alone are 5 units


def test_gemini_schema_object_without_properties_is_valid_for_gemini():
    # Gemini rejects an OBJECT schema with no properties (HTTP 400): a map-like field must not
    # become {"type": "OBJECT"}.
    s = llm.gemini_schema({"type": "object", "properties": {
        "extra": {"type": "object", "additionalProperties": {"type": "string"}}}})
    inner = s["properties"]["extra"]
    assert not (inner["type"] == "OBJECT" and not inner.get("properties")), inner


def test_gemini_schema_enum_only_on_strings():
    # Gemini accepts enum only with type STRING; a numeric enum becomes STRING values on a NUMBER.
    s = llm.gemini_schema({"type": "number", "enum": [20, 10, 5.5, 0]})
    assert not ("enum" in s and s["type"] != "STRING"), s


def test_gemini_schema_format_matches_type():
    s = llm.gemini_schema({"type": "string", "format": "float"})
    assert s.get("format") in (None, "enum", "date-time"), s
