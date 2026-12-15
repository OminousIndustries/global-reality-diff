"""Secret-hygiene suite: static checks over the repo + runtime redaction
behavior. Real credentials must never exist in code, tests, templates, or
responses; tests only ever use the explicit dummy keys from conftest."""

from __future__ import annotations

import logging
import re
from pathlib import Path

from app.config import Settings, install_secret_redaction, sanitize_payload
from tests.conftest import DUMMY_LLM_KEY, DUMMY_OXYLABS_KEY, make_settings

PROJECT_ROOT = Path(__file__).resolve().parents[1]

SKIP_DIRS = {".venv", ".git", "__pycache__", ".pytest_cache", "node_modules"}
SCAN_SUFFIXES = {".py", ".js", ".css", ".html", ".md", ".txt", ".ini", ".sh", ".example"}


def _repo_files():
    for path in PROJECT_ROOT.rglob("*"):
        if not path.is_file():
            continue
        if any(part in SKIP_DIRS for part in path.relative_to(PROJECT_ROOT).parts):
            continue
        if path.name == ".env":  # the gitignored local file is allowed to hold the key
            continue
        if path.suffix in SCAN_SUFFIXES or path.name in {".gitignore", ".env.example"}:
            yield path


# Long base64/hex-ish credential-looking literals (40+ chars).
_CREDENTIAL_LIKE_RE = re.compile(r"[A-Za-z0-9_\-]{40,}={0,2}")


def test_no_credential_like_literals_in_source_tree():
    offenders = []
    for path in _repo_files():
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for match in _CREDENTIAL_LIKE_RE.finditer(text):
            token = match.group(0)
            # Allow the explicit dummy keys (tests only) and obvious placeholders.
            if token in (DUMMY_OXYLABS_KEY, DUMMY_LLM_KEY):
                continue
            if "NEVER-REAL" in token or "PLACEHOLDER" in token.upper():
                continue
            # Ignore decorative separator runs (docstring/rules lines) which
            # contain no alphanumeric mix and can never be credentials.
            if not (re.search(r"[A-Za-z]", token) and re.search(r"\d", token)):
                continue
            # Ignore Python identifiers such as long test_* function names.
            if token.startswith(("test_", "def_", "class_", "async_")):
                continue
            offenders.append(f"{path.relative_to(PROJECT_ROOT)}: {token[:24]}...")
    assert not offenders, "credential-like literals found:\n" + "\n".join(offenders[:10])


def test_env_example_contains_only_empty_secret_placeholders():
    text = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")
    assignments = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        assignments[key.strip()] = value.strip()
    # Secrets must be present but EMPTY in the template.
    assert assignments.get("OXYLABS_WEB_API_KEY") == ""
    assert assignments.get("LOCAL_LLM_API_KEY") == ""
    # Non-secret defaults may be documented.
    assert assignments.get("LOCAL_LLM_BASE_URL", "").startswith("http")
    assert assignments.get("LOCAL_LLM_MODEL") == "qwen4-35b-a3b"
    assert assignments.get("LOCAL_LLM_REASONING_EFFORT") in ("off", "low", "high", "xhigh")


def test_gitignore_covers_env_file():
    text = (PROJECT_ROOT / ".gitignore").read_text(encoding="utf-8")
    assert ".env" in text
    assert ".venv" in text


def test_public_dict_and_secrets_scope():
    settings = make_settings()
    public = settings.public_dict()
    assert DUMMY_OXYLABS_KEY not in str(public)
    assert DUMMY_LLM_KEY not in str(public)
    assert set(public) == {
        "oxylabs_configured",
        "local_llm_api_key_configured",
        "local_llm_base_url",
        "local_llm_model",
        "local_llm_reasoning_effort",
        "demo_mode",
    }
    # secrets() returns them, but only for server-side redaction use.
    assert set(settings.secrets()) == {DUMMY_OXYLABS_KEY, DUMMY_LLM_KEY}


def test_sanitize_payload_redacts_secret_looking_keys():
    payload = {
        "query": "best hatchback",
        "Authorization": f"Bearer {DUMMY_OXYLABS_KEY}",
        "nested": {"api_key": DUMMY_LLM_KEY, "location": "US"},
        "list": [{"token": "abc"}, {"url": "https://x.test"}],
    }
    cleaned = sanitize_payload(payload)
    assert cleaned["Authorization"] == "[REDACTED]"
    assert cleaned["nested"]["api_key"] == "[REDACTED]"
    assert cleaned["list"][0]["token"] == "[REDACTED]"
    assert cleaned["query"] == "best hatchback"
    assert cleaned["nested"]["location"] == "US"


def test_secret_redaction_filter_rewrites_log_records():
    settings = make_settings()
    logger = logging.getLogger("grd.test-redaction")
    handler = logging.StreamHandler()
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    # Install the same filter the app installs at startup.
    from app.config import SecretRedactionFilter

    handler.addFilter(SecretRedactionFilter(settings.secrets))

    records: list[str] = []

    class Capture(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    capture = Capture()
    logger.addHandler(capture)
    capture.addFilter(SecretRedactionFilter(settings.secrets))

    logger.info("calling with key %s and %s", DUMMY_OXYLABS_KEY, DUMMY_LLM_KEY)
    assert records
    assert DUMMY_OXYLABS_KEY not in records[0]
    assert DUMMY_LLM_KEY not in records[0]
    assert "[REDACTED]" in records[0]
    logger.removeHandler(handler)
    logger.removeHandler(capture)


def test_config_module_has_no_hardcoded_secrets():
    text = (PROJECT_ROOT / "app" / "config.py").read_text(encoding="utf-8")
    assert "OXYLABS_WEB_API_KEY" in text  # referenced as env var name only
    for match in re.finditer(r"=\s*['\"]([A-Za-z0-9_\-]{20,})['\"]", text):
        assert match.group(1) not in (DUMMY_OXYLABS_KEY, DUMMY_LLM_KEY)
