"""Shared fixtures. Tests never call a real model or a real ERP."""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

INBOX = ROOT / "inbox"
SCHEMA = ROOT / "schema" / "result.schema.json"
MOCK_ERP_DIR = ROOT / "mock_erp"
ERP_TOKEN = "dev-token"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class MockErp:
    def __init__(self, url: str, log_path: Path, proc: subprocess.Popen):
        self.url = url
        self.token = ERP_TOKEN
        self.log_path = log_path
        self.proc = proc

    def actions(self) -> list[dict]:
        if not self.log_path.exists():
            return []
        return [json.loads(l) for l in self.log_path.read_text().splitlines() if l.strip()]


def _start_mock_erp(tmp: Path) -> MockErp:
    if importlib.util.find_spec("uvicorn") is None or importlib.util.find_spec("fastapi") is None:
        pytest.skip("uvicorn/fastapi not installed: mock ERP unavailable")
    seed = tmp / "seed.json"
    shutil.copy(MOCK_ERP_DIR / "seed.json", seed)
    log_path = tmp / "actions.log"
    port = _free_port()
    env = dict(os.environ, ERP_TOKEN=ERP_TOKEN, ERP_SEED=str(seed), ERP_ACTION_LOG=str(log_path),
               PYTHONDONTWRITEBYTECODE="1")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", str(port),
         "--log-level", "warning"],
        cwd=str(MOCK_ERP_DIR), env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    )
    url = f"http://127.0.0.1:{port}"
    import httpx

    deadline = time.time() + 20
    while time.time() < deadline:
        if proc.poll() is not None:
            err = proc.stderr.read().decode(errors="replace") if proc.stderr else ""
            pytest.skip(f"mock ERP failed to start: {err[-500:]}")
        try:
            if httpx.get(url + "/health", timeout=1, trust_env=False).status_code == 200:
                return MockErp(url, log_path, proc)
        except httpx.HTTPError:
            pass
        time.sleep(0.1)
    proc.kill()
    pytest.skip("mock ERP did not start in time")


def _stop(erp: MockErp) -> None:
    erp.proc.terminate()
    try:
        erp.proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        erp.proc.kill()


@pytest.fixture
def mock_erp(tmp_path):
    """A fresh mock ERP (own seed copy and action log) for one test."""
    erp = _start_mock_erp(tmp_path)
    yield erp
    _stop(erp)


@pytest.fixture(scope="module")
def mock_erp_shared(tmp_path_factory):
    """A mock ERP shared by the read-only tests of one module."""
    erp = _start_mock_erp(tmp_path_factory.mktemp("erp"))
    yield erp
    _stop(erp)
