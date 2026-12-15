"""Configuration loading and secret hygiene for Global Reality Diff.

Secrets (``OXYLABS_WEB_API_KEY``, ``LOCAL_LLM_API_KEY``) live only in the
environment or the local, gitignored ``.env`` file. They are:

* never included in API responses (only boolean ``*_configured`` flags are),
* never written to logs (a redacting filter is installed at app startup),
* never placed in ``.env.example``, tests, or source code.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Optional
from urllib.parse import urlparse

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[1]
FRONTEND_DIR = PROJECT_ROOT / "frontend"
ENV_FILE = PROJECT_ROOT / ".env"

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
OXYLABS_BASE_URL = "https://webapi.oxylabs.io"
DEFAULT_LLM_BASE_URL = "http://127.0.0.1:30000/v1"
DEFAULT_LLM_MODEL = "qwen4-35b-a3b"
DEFAULT_REASONING_EFFORT = "low"
ALLOWED_REASONING_EFFORTS: tuple[str, ...] = ("off", "low", "high", "xhigh")

_TRUTHY = ("1", "true", "yes", "on")


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------
@dataclass
class Settings:
    """Runtime configuration. Mutated live via ``POST /api/settings``.

    Only non-secret fields may ever be serialized (see :meth:`public_dict`).
    """

    oxylabs_web_api_key: str = ""
    local_llm_base_url: str = DEFAULT_LLM_BASE_URL
    local_llm_api_key: str = ""
    local_llm_model: str = DEFAULT_LLM_MODEL
    local_llm_reasoning_effort: str = DEFAULT_REASONING_EFFORT
    demo_mode: bool = True

    # -- derived, non-secret flags -----------------------------------------
    @property
    def oxylabs_configured(self) -> bool:
        return bool(self.oxylabs_web_api_key.strip())

    @property
    def local_llm_api_key_configured(self) -> bool:
        return bool(self.local_llm_api_key.strip())

    def secrets(self) -> list[str]:
        """Actual secret values. Server-side only — never serialized/logged."""
        out: list[str] = []
        if self.oxylabs_web_api_key.strip():
            out.append(self.oxylabs_web_api_key.strip())
        if self.local_llm_api_key.strip():
            out.append(self.local_llm_api_key.strip())
        return out

    def public_dict(self) -> dict[str, Any]:
        """Safe, non-secret view for API responses and logs."""
        return {
            "oxylabs_configured": self.oxylabs_configured,
            "local_llm_api_key_configured": self.local_llm_api_key_configured,
            "local_llm_base_url": self.local_llm_base_url,
            "local_llm_model": self.local_llm_model,
            "local_llm_reasoning_effort": self.local_llm_reasoning_effort,
            "demo_mode": self.demo_mode,
        }


def validate_base_url(url: str) -> str:
    """Validate an OpenAI-compatible base URL; append ``/v1`` when missing."""
    cleaned = (url or "").strip().rstrip("/")
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("local_llm_base_url must be an absolute http(s) URL")
    if not parsed.hostname or parsed.username is not None or parsed.password is not None:
        raise ValueError("Provide a host without credentials. Use LOCAL_LLM_API_KEY for the token.")
    if parsed.query or parsed.fragment:
        raise ValueError("The model URL cannot contain a query string or fragment.")
    path = parsed.path.rstrip("/")
    if not path:
        cleaned = f"{cleaned}/v1"
    return cleaned


def validate_reasoning_effort(value: str) -> str:
    normalized = (value or "").strip().lower()
    if normalized not in ALLOWED_REASONING_EFFORTS:
        allowed = ", ".join(ALLOWED_REASONING_EFFORTS)
        raise ValueError(f"reasoning_effort must be one of: {allowed}")
    return normalized


def load_settings(env_file: Optional[Path] = None) -> Settings:
    """Load settings from the environment plus an optional ``.env`` file.

    Real environment variables always win over ``.env`` values
    (``load_dotenv(override=False)``).
    """
    path = Path(env_file) if env_file is not None else ENV_FILE
    if path.exists():
        load_dotenv(dotenv_path=path, override=False)
    return Settings(
        oxylabs_web_api_key=os.environ.get("OXYLABS_WEB_API_KEY", "").strip(),
        local_llm_base_url=validate_base_url(
            os.environ.get("LOCAL_LLM_BASE_URL", DEFAULT_LLM_BASE_URL)
        ),
        local_llm_api_key=os.environ.get("LOCAL_LLM_API_KEY", "").strip(),
        local_llm_model=(
            os.environ.get("LOCAL_LLM_MODEL", DEFAULT_LLM_MODEL).strip()
            or DEFAULT_LLM_MODEL
        ),
        local_llm_reasoning_effort=validate_reasoning_effort(
            os.environ.get("LOCAL_LLM_REASONING_EFFORT", DEFAULT_REASONING_EFFORT)
        ),
        demo_mode=os.environ.get("DEMO_MODE", "true").strip().lower() in _TRUTHY,
    )


# ---------------------------------------------------------------------------
# Secret-redaction helpers
# ---------------------------------------------------------------------------
_SECRET_KEY_RE = re.compile(
    r"(authorization|api[_-]?key|token|secret|password|credential)", re.IGNORECASE
)


def sanitize_payload(payload: Any) -> Any:
    """Deep-copy a JSON-ish payload with secret-looking values redacted.

    Used for SSE ``inspector_event`` payloads so request bodies can be shown
    in the API Inspector drawer without ever leaking credentials.
    """
    if isinstance(payload, dict):
        out: dict[str, Any] = {}
        for key, value in payload.items():
            if isinstance(key, str) and _SECRET_KEY_RE.search(key):
                out[key] = "[REDACTED]"
            else:
                out[key] = sanitize_payload(value)
        return out
    if isinstance(payload, (list, tuple)):
        return [sanitize_payload(item) for item in payload]
    return payload


class SecretRedactionFilter(logging.Filter):
    """Logging filter that strips known secret values from every log record."""

    def __init__(self, get_secrets: Callable[[], Iterable[str]]):
        super().__init__()
        self._get_secrets = get_secrets

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            secrets = [s for s in self._get_secrets() if s and len(s) >= 8]
        except Exception:  # pragma: no cover - defensive
            return True
        if not secrets:
            return True
        message = record.getMessage()
        redacted = message
        for secret in secrets:
            if secret in redacted:
                redacted = redacted.replace(secret, "[REDACTED]")
        if redacted != message:
            record.msg = redacted
            record.args = ()  # message is already fully formatted
        return True


def install_secret_redaction(get_secrets: Callable[[], Iterable[str]]) -> None:
    """Attach the redaction filter to every handler of the root logger."""
    root = logging.getLogger()
    for handler in root.handlers:
        if not any(isinstance(f, SecretRedactionFilter) for f in handler.filters):
            handler.addFilter(SecretRedactionFilter(get_secrets))
