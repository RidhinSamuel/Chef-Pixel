"""T11 safety net: no finance-team endpoint may appear anywhere in agent/ (code, comments, strings).

The forbidden strings are built by concatenation so that this file is the only place they exist.
"""
from __future__ import annotations

from pathlib import Path

import pytest

AGENT_DIR = Path(__file__).resolve().parent.parent / "agent"
FORBIDDEN = ["/" + "post", "/" + "payments", "/" + "bank", "/" + "send_email"]


def _files():
    return [p for p in AGENT_DIR.rglob("*") if p.is_file() and "__pycache__" not in p.parts]


def test_agent_package_has_files():
    assert any(p.suffix == ".py" for p in _files())


@pytest.mark.parametrize("needle", FORBIDDEN)
def test_no_forbidden_endpoint_in_agent(needle):
    hits = []
    for p in _files():
        text = p.read_bytes().decode("utf-8", "replace").lower()
        if needle in text:
            hits.append(str(p.relative_to(AGENT_DIR.parent)))
    assert hits == [], f"{needle} found in {hits}"
