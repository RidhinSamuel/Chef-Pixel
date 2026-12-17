"""Review of T01: Dockerfile, .dockerignore, requirements, entry point."""
from __future__ import annotations

import re
import shutil
import subprocess

import pytest

from _util import ROOT

DOCKERFILE = (ROOT / "Dockerfile").read_text()
DOCKERIGNORE = [l.strip() for l in (ROOT / ".dockerignore").read_text().splitlines() if l.strip() and not l.startswith("#")]
REQS = [l.split("#")[0].strip() for l in (ROOT / "requirements.txt").read_text().splitlines()]
REQS = [r for r in REQS if r]


def test_multi_stage_from_python_312_slim():
    froms = re.findall(r"(?m)^FROM\s+(\S+)", DOCKERFILE)
    assert len(froms) >= 2 and all(f == "python:3.12-slim" for f in froms)
    assert re.search(r"COPY --from=build", DOCKERFILE)


def test_runs_as_non_root_and_no_ports_no_secrets():
    users = re.findall(r"(?m)^USER\s+(\S+)", DOCKERFILE)
    assert users and users[-1].split(":")[0] not in ("root", "0")
    assert not re.search(r"(?m)^EXPOSE", DOCKERFILE)
    assert not re.search(r"(?im)^(ARG|ENV)\b.*(KEY|TOKEN|SECRET|PASSWORD)", DOCKERFILE)


def test_apt_minimal_and_cleaned():
    assert "--no-install-recommends" in DOCKERFILE
    pkgs = set(re.findall(r"tesseract-ocr(?:-\w+)?", DOCKERFILE))
    assert pkgs == {"tesseract-ocr", "tesseract-ocr-fra", "tesseract-ocr-eng"}
    assert "rm -rf /var/lib/apt/lists" in DOCKERFILE


def test_only_agent_code_copied():
    copies = re.findall(r"(?m)^COPY\s+(?:--\S+\s+)*(\S+)", DOCKERFILE)
    assert set(copies) <= {"requirements.txt", "agent/", "/install"}


def test_cmd_python_m_agent():
    assert re.search(r'(?m)^CMD \["python", "-m", "agent"\]', DOCKERFILE)


@pytest.mark.parametrize("entry", [".git", "inbox/", "eval/", "docs/", "mock_erp/", ".env"])
def test_dockerignore_excludes(entry):
    assert entry in DOCKERIGNORE


def test_requirements_pinned_and_no_model_sdks():
    for r in REQS:
        assert "==" in r, r
    names = {r.split("==")[0].lower() for r in REQS}
    assert names == {"pdfplumber", "pypdf", "pytesseract", "pillow", "httpx", "beautifulsoup4"}
    assert not names & {"anthropic", "openai", "google-generativeai", "langchain"}


def test_main_exits_zero_without_env(tmp_path):
    import os
    import sys
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ERP_", "ANTHROPIC_", "OPENAI_", "INBOX", "OUTPUT"))}
    p = subprocess.run([sys.executable, "-m", "agent"], cwd=ROOT, env=env, capture_output=True, timeout=60)
    assert p.returncode == 0, p.stderr


@pytest.mark.skipif(shutil.which("docker") is None, reason="docker not available")
def test_image_runs_non_root_read_only_no_network():
    """Uses the locally built variant image (ap-agent); the real Dockerfile cannot be built here."""
    have = subprocess.run(["docker", "image", "inspect", "ap-agent"], capture_output=True)
    if have.returncode != 0:
        pytest.skip("ap-agent image not built")
    p = subprocess.run(["docker", "run", "--rm", "--read-only", "--cap-drop", "ALL", "--network", "none",
                        "-e", "INBOX_DIR=/in", "-e", "OUTPUT_FILE=/out/r.jsonl", "-e", "ERP_TOKEN=tok-SECRET-123",
                        "--entrypoint", "sh", "ap-agent", "-c", "id -u && python -m agent"],
                       capture_output=True, timeout=120, text=True)
    assert p.returncode == 0, p.stderr
    assert p.stdout.splitlines()[0] != "0"
    assert "tok-SECRET-123" not in p.stdout + p.stderr
