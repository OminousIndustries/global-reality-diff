"""Async client for the Oxylabs Web API (https://webapi.oxylabs.io).

Implements the contract published at
https://developers.oxylabs.io/products/web-api/for-agents.md :

* Base URL ``https://webapi.oxylabs.io`` with ``Authorization: Bearer <key>``.
* ``POST /v1/search`` accepts ONLY ``{"query", "max_results", "location"}`` —
  unknown fields are rejected with 400, so we send nothing else.
* ``POST /v1/scrape`` accepts ``{"url", "location", "output", "run_js",
  "device", "json"}``; ``output: ["screenshot"]`` always requires
  ``run_js: true`` (enforced client-side here).
* Success is detected as ANY 2xx status (never a literal 200/201 check).
* Retries ONLY on transport timeouts and HTTP 408 / 429 / 5xx, with
  exponential backoff + jitter, max 3 attempts. 400 / 401 are never retried.
* Errors are surfaced as RFC 9457 problem details (``title`` / ``detail`` /
  ``errors[].pointer``) together with ``metadata.request_id``.
* Scrape calls use a generous 150 s timeout (JS rendering can be slow).
* Results are parsed defensively; per-run caches prevent duplicate scrapes.
* Every real HTTP call increments the session-wide API call counter.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import random
import time
from dataclasses import dataclass, field, replace
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import urlparse

import httpx

from .config import OXYLABS_BASE_URL, sanitize_payload
from .parser import extract_json_object

# ---------------------------------------------------------------------------
# Spec constants
# ---------------------------------------------------------------------------
SEARCH_TIMEOUT_SECONDS = 60.0
SCRAPE_TIMEOUT_SECONDS = 150.0  # generous: run_js scrapes render real pages
CONNECTION_TIMEOUT_SECONDS = 15.0
MAX_ATTEMPTS = 3
RETRYABLE_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504})
MAX_QUERY_LENGTH = 2048
MAX_RESULTS_LIMIT = 20
AI_PARSE_PROMPT = (
    "Extract the main headline, core claim or sentiment, any prices or key "
    "specs mentioned, and primary entities."
)


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------
class OxylabsError(RuntimeError):
    """Base error carrying RFC 9457 problem details when available."""

    def __init__(
        self,
        message: str,
        *,
        path: Optional[str] = None,
        status: Optional[int] = None,
        title: Optional[str] = None,
        detail: Optional[str] = None,
        errors: Optional[list[dict[str, Any]]] = None,
        request_id: Optional[str] = None,
        attempts: int = 0,
        retriable: bool = False,
    ) -> None:
        super().__init__(message)
        self.path = path
        self.status = status
        self.title = title
        self.detail = detail
        self.errors = errors or []
        self.request_id = request_id
        self.attempts = attempts
        self.retriable = retriable

    def to_dict(self) -> dict[str, Any]:
        return {
            "error": type(self).__name__,
            "path": self.path,
            "status": self.status,
            "title": self.title,
            "detail": self.detail,
            "errors": self.errors,
            "request_id": self.request_id,
            "attempts": self.attempts,
            "retriable": self.retriable,
        }


class OxylabsValidationError(OxylabsError):
    """400 — invalid request fields. Never retried; see ``errors[].pointer``."""


class OxylabsAuthError(OxylabsError):
    """401 — credential problem. Never retried."""


class OxylabsConfigError(OxylabsError):
    """``OXYLABS_WEB_API_KEY`` missing client-side."""


class OxylabsInputError(OxylabsError, ValueError):
    """Client-side input validation (query length, screenshot/run_js rule...)."""


class OxylabsTransportError(OxylabsError):
    """Network failure after all retry attempts were exhausted."""


# ---------------------------------------------------------------------------
# Response models
# ---------------------------------------------------------------------------
@dataclass
class SearchResult:
    title: str = ""
    url: str = ""
    position: Optional[int] = None
    snippet: str = ""


@dataclass
class SearchResponse:
    query: str
    location: Optional[str] = None
    results: list[SearchResult] = field(default_factory=list)
    request_id: Optional[str] = None
    state: str = ""
    http_status: int = 200
    latency_ms: int = 0
    cached: bool = False
    demo: bool = False
    request_payload: dict[str, Any] = field(default_factory=dict)


@dataclass
class ScrapeResponse:
    requested_url: str
    url: str  # final URL after redirects
    location: Optional[str] = None
    markdown: str = ""
    screenshot_bytes: Optional[bytes] = None
    ai_json: Any = None  # dict when output includes "json"
    request_id: Optional[str] = None
    http_status: int = 200
    latency_ms: int = 0
    cached: bool = False
    demo: bool = False
    request_payload: dict[str, Any] = field(default_factory=dict)


class ApiCounter:
    """Session-wide Oxylabs call counters.

    * ``real_calls`` — every actual HTTP call made to webapi.oxylabs.io
      (counted per attempt, including retries).
    * ``simulated_calls`` — demo-mode calls, transparently tracked separately
      so demo rehearsals never masquerade as live credit burn.
    """

    def __init__(self) -> None:
        self._real_calls = 0
        self._simulated_calls = 0

    @property
    def real_calls(self) -> int:
        return self._real_calls

    @property
    def simulated_calls(self) -> int:
        return self._simulated_calls

    def record_real(self, count: int = 1) -> None:
        self._real_calls += count

    def record_simulated(self, count: int = 1) -> None:
        self._simulated_calls += count

    def reset(self) -> None:
        self._real_calls = 0
        self._simulated_calls = 0

    def snapshot(self) -> dict[str, int]:
        return {
            "oxylabs_real_calls": self._real_calls,
            "oxylabs_simulated_calls": self._simulated_calls,
        }


# ---------------------------------------------------------------------------
# Defensive parsing helpers
# ---------------------------------------------------------------------------
def _safe_json(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return None


def parse_problem(body: Any, status_code: int) -> dict[str, Any]:
    """Parse an RFC 9457 problem body defensively."""
    info: dict[str, Any] = {
        "title": f"HTTP_{status_code}",
        "detail": "",
        "errors": [],
        "request_id": None,
    }
    if not isinstance(body, dict):
        return info
    title = body.get("title")
    if isinstance(title, str) and title.strip():
        info["title"] = title.strip()
    detail = body.get("detail")
    if isinstance(detail, str):
        info["detail"] = detail[:500]
    raw_errors = body.get("errors")
    if isinstance(raw_errors, list):
        for entry in raw_errors:
            if isinstance(entry, dict):
                info["errors"].append(
                    {
                        "pointer": entry.get("pointer"),
                        "detail": str(entry.get("detail", ""))[:300],
                    }
                )
    metadata = body.get("metadata")
    if isinstance(metadata, dict) and metadata.get("request_id") is not None:
        info["request_id"] = str(metadata["request_id"])
    return info


def _snippet_from_item(item: dict[str, Any]) -> str:
    """Snippet from ``outline`` (list of strings, per official spec), with
    fallbacks to ``overview`` / ``snippet`` / ``description``."""
    outline = item.get("outline")
    if isinstance(outline, list):
        parts = [p.strip() for p in outline if isinstance(p, str) and p.strip()]
        if parts:
            return " ".join(parts)
    elif isinstance(outline, str) and outline.strip():
        return outline.strip()
    for key in ("overview", "snippet", "description"):
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, list):
            parts = [p.strip() for p in value if isinstance(p, str) and p.strip()]
            if parts:
                return " ".join(parts)
    return ""


def parse_search_response(
    data: Any, *, query: str, location: Optional[str], http_status: int = 200, latency_ms: int = 0
) -> SearchResponse:
    if not isinstance(data, dict):
        return SearchResponse(query=query, location=location, http_status=http_status, latency_ms=latency_ms)
    results: list[SearchResult] = []
    raw_results = data.get("results")
    if isinstance(raw_results, list):
        for item in raw_results:
            if not isinstance(item, dict):
                continue
            url = item.get("url")
            title = item.get("title")
            position: Optional[int] = None
            metadata = item.get("metadata")
            if isinstance(metadata, dict):
                raw_position = metadata.get("position")
                if isinstance(raw_position, int) and not isinstance(raw_position, bool):
                    position = raw_position
                elif isinstance(raw_position, str) and raw_position.isdigit():
                    position = int(raw_position)
            results.append(
                SearchResult(
                    title=title.strip() if isinstance(title, str) else "",
                    url=url.strip() if isinstance(url, str) else "",
                    position=position,
                    snippet=_snippet_from_item(item),
                )
            )
    metadata = data.get("metadata")
    request_id = None
    if isinstance(metadata, dict) and metadata.get("request_id") is not None:
        request_id = str(metadata["request_id"])
    return SearchResponse(
        query=query,
        location=location,
        results=results,
        request_id=request_id,
        state=str(data.get("state") or ""),
        http_status=http_status,
        latency_ms=latency_ms,
    )


def _decode_base64(value: str) -> Optional[bytes]:
    try:
        return base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        try:
            return base64.b64decode(value)
        except Exception:
            return None


def parse_screenshot(value: Any) -> Optional[bytes]:
    """Handle raw base64 strings, data URIs, or nested objects defensively."""
    if value is None:
        return None
    if isinstance(value, (bytes, bytearray)):
        return bytes(value) if len(value) else None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.startswith("data:"):
            _, marker, payload = text.partition("base64,")
            if not marker:
                payload = text.partition(",")[2]
            return _decode_base64(payload)
        return _decode_base64(text)
    if isinstance(value, dict):
        for key in ("content", "screenshot", "base64", "data", "image", "file"):
            if key in value:
                nested = parse_screenshot(value[key])
                if nested:
                    return nested
    return None


def parse_ai_json(value: Any) -> Any:
    """AI-parsing ``json`` output: dict, JSON string, or fenced JSON string."""
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            obj, _ = extract_json_object(text)
            return obj
    return None


def parse_scrape_response(
    data: Any,
    *,
    requested_url: str,
    location: Optional[str],
    http_status: int = 200,
    latency_ms: int = 0,
) -> ScrapeResponse:
    result: dict[str, Any] = {}
    if isinstance(data, dict):
        results = data.get("results")
        if isinstance(results, list) and results and isinstance(results[0], dict):
            result = results[0]
        elif isinstance(results, dict):
            result = results
    final_url = result.get("url")
    if not (isinstance(final_url, str) and final_url.strip()):
        final_url = requested_url
    markdown = result.get("markdown")
    if not isinstance(markdown, str):
        markdown = ""
    metadata = data.get("metadata") if isinstance(data, dict) else None
    request_id = None
    if isinstance(metadata, dict) and metadata.get("request_id") is not None:
        request_id = str(metadata["request_id"])
    return ScrapeResponse(
        requested_url=requested_url,
        url=final_url.strip() if isinstance(final_url, str) else requested_url,
        location=location,
        markdown=markdown,
        screenshot_bytes=parse_screenshot(result.get("screenshot")),
        ai_json=parse_ai_json(result.get("json")),
        request_id=request_id,
        http_status=http_status,
        latency_ms=latency_ms,
    )


def _backoff_delay(attempt: int) -> float:
    """Exponential backoff with jitter (``attempt`` is 1-based)."""
    base = min(0.5 * (2 ** (attempt - 1)), 4.0)
    return base + random.uniform(0.0, 0.25)


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------
class OxylabsClient:
    """Async Oxylabs Web API client with retries, caching, and call counting.

    One client instance is created per pipeline run, so its caches give the
    required per-run URL deduplication semantics.
    """

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = OXYLABS_BASE_URL,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        counter: Optional[ApiCounter] = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._api_key = (api_key or "").strip()
        self.base_url = base_url.rstrip("/")
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            timeout=httpx.Timeout(SEARCH_TIMEOUT_SECONDS, connect=CONNECTION_TIMEOUT_SECONDS),
            transport=transport,
            headers={"User-Agent": "global-reality-diff/0.1 (research client)"},
        )
        self.counter = counter if counter is not None else ApiCounter()
        self._sleep = sleep
        # Timeouts are exposed as attributes so tests can assert the spec
        # values (150 s scrape / generous search) without touching the wire.
        self.search_timeout = SEARCH_TIMEOUT_SECONDS
        self.scrape_timeout = SCRAPE_TIMEOUT_SECONDS
        # Per-run caches (fresh client per run => per-run cache semantics).
        self._search_cache: dict[tuple, SearchResponse] = {}
        self._scrape_cache: dict[tuple, ScrapeResponse] = {}

    async def aclose(self) -> None:
        await self._client.aclose()

    # -- low-level POST with retry policy ----------------------------------
    async def _post(
        self, path: str, payload: dict[str, Any], *, timeout: float
    ) -> tuple[Any, int, int]:
        if not self._api_key:
            raise OxylabsConfigError(
                "OXYLABS_WEB_API_KEY is not set — configure it in .env or run with demo_mode=true."
            )
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        last_error: Optional[OxylabsError] = None
        for attempt in range(1, MAX_ATTEMPTS + 1):
            # Every attempt is a real call to the Oxylabs API — count it.
            self.counter.record_real()
            started = time.monotonic()
            try:
                response = await self._client.post(
                    path, json=payload, headers=headers, timeout=timeout
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = OxylabsTransportError(
                    f"{path} -> transport error: {type(exc).__name__}",
                    path=path,
                    attempts=attempt,
                    retriable=True,
                )
                if attempt < MAX_ATTEMPTS:
                    await self._sleep(_backoff_delay(attempt))
                    continue
                raise last_error from exc
            latency_ms = int((time.monotonic() - started) * 1000)
            if 200 <= response.status_code < 300:  # success = ANY 2xx
                return _safe_json(response), response.status_code, latency_ms
            problem = parse_problem(_safe_json(response), response.status_code)
            error = self._build_error(path, response.status_code, problem, attempt)
            if response.status_code in RETRYABLE_STATUS_CODES and attempt < MAX_ATTEMPTS:
                last_error = error
                await self._sleep(_backoff_delay(attempt))
                continue
            raise error  # 400/401 (never retried) or retries exhausted
        raise last_error or OxylabsError("unreachable", path=path)  # pragma: no cover

    @staticmethod
    def _build_error(
        path: str, status: int, problem: dict[str, Any], attempt: int
    ) -> OxylabsError:
        message = f"{path} -> {status}: {problem.get('title') or 'error'}"
        if problem.get("detail"):
            message += f" — {problem['detail'][:200]}"
        pointers = [e.get("pointer") for e in problem.get("errors", []) if e.get("pointer")]
        if pointers:
            message += f" (fields: {', '.join(str(p) for p in pointers)})"
        if problem.get("request_id"):
            message += f" [request_id={problem['request_id']}]"
        kwargs: dict[str, Any] = dict(
            path=path,
            status=status,
            title=problem.get("title"),
            detail=problem.get("detail"),
            errors=problem.get("errors", []),
            request_id=problem.get("request_id"),
            attempts=attempt,
            retriable=status in RETRYABLE_STATUS_CODES,
        )
        if status == 401:
            return OxylabsAuthError(message, **kwargs)
        if status == 400:
            return OxylabsValidationError(message, **kwargs)
        return OxylabsError(message, **kwargs)

    # -- public API ----------------------------------------------------------
    async def search(
        self, query: str, *, location: Optional[str] = None, max_results: int = 5
    ) -> SearchResponse:
        """``POST /v1/search`` — exact documented payload, nothing else."""
        cleaned = (query or "").strip()
        if not cleaned:
            raise OxylabsInputError("query must not be empty")
        if len(cleaned) > MAX_QUERY_LENGTH:
            raise OxylabsInputError(
                f"query must be <= {MAX_QUERY_LENGTH} characters (got {len(cleaned)})"
            )
        try:
            max_results = int(max_results)
        except (TypeError, ValueError):
            max_results = 5
        max_results = max(1, min(max_results, MAX_RESULTS_LIMIT))
        loc = location.strip().upper() if location else None
        if loc and (len(loc) != 2 or not loc.isalpha()):
            raise OxylabsInputError(
                "location must be an ISO 3166-1 alpha-2 country code (e.g. 'US', 'DE')"
            )
        cache_key = (cleaned, loc, max_results)
        cached = self._search_cache.get(cache_key)
        if cached is not None:
            return replace(cached, cached=True)
        payload: dict[str, Any] = {"query": cleaned, "max_results": max_results}
        if loc:
            payload["location"] = loc
        body, status, latency = await self._post("/v1/search", payload, timeout=self.search_timeout)
        parsed = parse_search_response(
            body, query=cleaned, location=loc, http_status=status, latency_ms=latency
        )
        parsed.request_payload = sanitize_payload(payload)
        self._search_cache[cache_key] = parsed
        return parsed

    async def scrape(
        self,
        url: str,
        *,
        output: list[str],
        location: Optional[str] = None,
        run_js: bool = False,
        device: Optional[str] = None,
        json_prompt: Optional[str] = None,
    ) -> ScrapeResponse:
        """``POST /v1/scrape`` with exact documented fields only."""
        cleaned_url = (url or "").strip()
        parsed_url = urlparse(cleaned_url)
        if parsed_url.scheme not in ("http", "https") or not parsed_url.netloc:
            raise OxylabsInputError("url must be an absolute http(s) URL")
        outputs = list(output)
        if not outputs:
            raise OxylabsInputError("output must not be empty")
        if "screenshot" in outputs and not run_js:
            # Oxylabs spec rule: screenshot always requires run_js: true.
            raise OxylabsInputError(
                "Oxylabs spec: output 'screenshot' requires run_js=true"
            )
        loc = location.strip().upper() if location else None
        cache_key = (
            "scrape",
            cleaned_url,
            loc,
            tuple(sorted(outputs)),
            bool(run_js),
            device,
            json_prompt,
        )
        cached = self._scrape_cache.get(cache_key)
        if cached is not None:
            return replace(cached, cached=True)
        payload: dict[str, Any] = {"url": cleaned_url}
        if loc:
            payload["location"] = loc
        if run_js:
            payload["run_js"] = True
        if device:
            payload["device"] = device
        payload["output"] = outputs
        if json_prompt and "json" in outputs:
            payload["json"] = {"prompt": json_prompt}
        body, status, latency = await self._post("/v1/scrape", payload, timeout=self.scrape_timeout)
        parsed = parse_scrape_response(
            body,
            requested_url=cleaned_url,
            location=loc,
            http_status=status,
            latency_ms=latency,
        )
        parsed.request_payload = sanitize_payload(payload)
        self._scrape_cache[cache_key] = parsed
        return parsed

    async def scrape_markdown(self, url: str, *, location: Optional[str] = None) -> ScrapeResponse:
        """Stage 2 — Deep Markdown: ``{"url", "location", "output": ["markdown"]}``."""
        return await self.scrape(url, output=["markdown"], location=location)

    async def scrape_visual(
        self, url: str, *, location: Optional[str] = None
    ) -> ScrapeResponse:
        """Stage 3 — Visual + AI Parsing:

        ``{"url", "location", "run_js": true, "device": "desktop",
        "output": ["screenshot", "json"], "json": {"prompt": ...}}``
        """
        return await self.scrape(
            url,
            output=["screenshot", "json"],
            location=location,
            run_js=True,
            device="desktop",
            json_prompt=AI_PARSE_PROMPT,
        )

    async def check_connection(self) -> dict[str, Any]:
        """``GET /v1/scrapers`` — discovery endpoint; burns no search/scrape credits."""
        if not self._api_key:
            return {
                "status": "unconfigured",
                "detail": "OXYLABS_WEB_API_KEY is not set",
            }
        try:
            # GET /v1/scrapers is a free discovery check (does not consume
            # billable search/scrape credits, so do not increment real_calls).
            response = await self._client.get(
                "/v1/scrapers",
                headers={"Authorization": f"Bearer {self._api_key}"},
                timeout=CONNECTION_TIMEOUT_SECONDS,
            )
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            return {
                "status": "network_error",
                "detail": f"{type(exc).__name__}: {str(exc)[:200]}",
            }
        if 200 <= response.status_code < 300:
            return {"status": "ok", "http_status": response.status_code}
        if response.status_code == 401:
            return {"status": "unauthorized", "http_status": 401, "detail": "API key rejected (401)"}
        problem = parse_problem(_safe_json(response), response.status_code)
        return {
            "status": "error",
            "http_status": response.status_code,
            "detail": f"{problem.get('title')}: {str(problem.get('detail'))[:200]}",
        }
