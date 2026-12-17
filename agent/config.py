"""Settings, read once from the environment (ARCHITECTURE section 3b, ticket T02).

Nothing here raises on a missing or malformed variable: a missing model variable only disables the
matching tier, and a malformed tunable falls back to its default. Secrets are never included in
``repr()`` so a settings object can be logged safely.
"""
from __future__ import annotations

import os
import threading
from dataclasses import dataclass, field, fields
from typing import Mapping

__all__ = ["Settings", "load_settings", "get_settings", "reset_settings"]

# Defaults for the tunables (ARCHITECTURE sections 3b and 9).
DEFAULT_DEADLINE_SECONDS = 1500  # 25 minutes, the scoring limit is 30
DEFAULT_WORKERS = 4  # the relay runs at most 4 calls at once
DEFAULT_BUDGET_SONNET_OFF = 1500  # cost units spent above which Sonnet is disabled
DEFAULT_BUDGET_CLOUD_OFF = 1850  # cost units spent above which cloud calls stop (relay cap 2000)
DEFAULT_HAIKU_MODEL = "claude-haiku-5-5"
DEFAULT_SONNET_MODEL = "claude-sonnet-5-5"
DEFAULT_LOCAL_MODEL = "local"


def _str(env: Mapping[str, str], name: str, default: str = "") -> str:
    value = env.get(name)
    if value is None:
        return default
    value = value.strip()
    return value if value else default


def _int(env: Mapping[str, str], name: str, default: int, minimum: int, maximum: int) -> int:
    raw = env.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        return default
    if value < minimum or value > maximum:
        return default
    return value


@dataclass(frozen=True)
class Settings:
    # Contract variables (README "The contract").
    inbox_dir: str = ""
    output_file: str = ""
    erp_url: str = ""
    erp_token: str = field(default="", repr=False)
    anthropic_base_url: str = ""
    anthropic_api_key: str = field(default="", repr=False)
    openai_base_url: str = ""
    openai_api_key: str = field(default="", repr=False)
    # Tunables.
    deadline_seconds: int = DEFAULT_DEADLINE_SECONDS
    workers: int = DEFAULT_WORKERS
    budget_sonnet_off: int = DEFAULT_BUDGET_SONNET_OFF
    budget_cloud_off: int = DEFAULT_BUDGET_CLOUD_OFF
    haiku_model: str = DEFAULT_HAIKU_MODEL
    sonnet_model: str = DEFAULT_SONNET_MODEL
    local_model: str = DEFAULT_LOCAL_MODEL
    # Development only (ARCHITECTURE section 3 item 9, ticket T08). Never the scored path.
    gemini_api_key: str = field(default="", repr=False)
    gemini_fast_model: str = ""
    gemini_strong_model: str = ""

    # --- Which tiers are usable. Missing variables disable a tier, they never crash. -------------
    @property
    def erp_enabled(self) -> bool:
        return bool(self.erp_url)

    @property
    def anthropic_enabled(self) -> bool:
        """Claude through the relay. Always the provider during scoring (key is set there)."""
        return bool(self.anthropic_api_key)

    @property
    def gemini_enabled(self) -> bool:
        """Gemini only when no Anthropic key is set (development only)."""
        return bool(self.gemini_api_key) and not self.anthropic_enabled

    @property
    def cloud_enabled(self) -> bool:
        return self.anthropic_enabled or self.gemini_enabled

    @property
    def cloud_provider(self) -> str | None:
        if self.anthropic_enabled:
            return "anthropic"
        if self.gemini_enabled:
            return "gemini"
        return None

    @property
    def local_enabled(self) -> bool:
        """The local open-weight model needs at least a base URL (the key may be a dummy)."""
        return bool(self.openai_base_url)

    def redacted(self) -> dict[str, object]:
        """A loggable view: secrets replaced by whether they are set."""
        out: dict[str, object] = {}
        for f in fields(self):
            value = getattr(self, f.name)
            if not f.repr:
                out[f.name] = "<set>" if value else "<unset>"
            else:
                out[f.name] = value
        return out


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    """Build settings from ``env`` (defaults to ``os.environ``). Never raises."""
    e: Mapping[str, str] = os.environ if env is None else env
    deadline = _int(e, "DEADLINE_SECONDS", DEFAULT_DEADLINE_SECONDS, 10, 24 * 3600)
    sonnet_off = _int(e, "BUDGET_SONNET_OFF", DEFAULT_BUDGET_SONNET_OFF, 0, 1_000_000)
    cloud_off = _int(e, "BUDGET_CLOUD_OFF", DEFAULT_BUDGET_CLOUD_OFF, 0, 1_000_000)
    if sonnet_off > cloud_off:  # Sonnet must switch off no later than the cloud as a whole.
        sonnet_off = cloud_off
    return Settings(
        inbox_dir=_str(e, "INBOX_DIR"),
        output_file=_str(e, "OUTPUT_FILE"),
        erp_url=_str(e, "ERP_URL").rstrip("/"),
        erp_token=_str(e, "ERP_TOKEN"),
        anthropic_base_url=_str(e, "ANTHROPIC_BASE_URL").rstrip("/"),
        anthropic_api_key=_str(e, "ANTHROPIC_API_KEY"),
        openai_base_url=_str(e, "OPENAI_BASE_URL").rstrip("/"),
        openai_api_key=_str(e, "OPENAI_API_KEY"),
        deadline_seconds=deadline,
        workers=_int(e, "WORKERS", DEFAULT_WORKERS, 1, 32),
        budget_sonnet_off=sonnet_off,
        budget_cloud_off=cloud_off,
        haiku_model=_str(e, "HAIKU_MODEL", DEFAULT_HAIKU_MODEL),
        sonnet_model=_str(e, "SONNET_MODEL", DEFAULT_SONNET_MODEL),
        local_model=_str(e, "LOCAL_MODEL", DEFAULT_LOCAL_MODEL),
        gemini_api_key=_str(e, "GEMINI_API_KEY"),
        gemini_fast_model=_str(e, "GEMINI_FAST_MODEL"),
        gemini_strong_model=_str(e, "GEMINI_STRONG_MODEL"),
    )


_lock = threading.Lock()
_settings: Settings | None = None


def get_settings() -> Settings:
    """The process-wide settings, read from the environment on first use."""
    global _settings
    with _lock:
        if _settings is None:
            _settings = load_settings()
        return _settings


def reset_settings(settings: Settings | None = None) -> None:
    """Tests only: replace (or forget) the cached settings."""
    global _settings
    with _lock:
        _settings = settings
