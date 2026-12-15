"""Async OpenAI-compatible client for the local Qwen4 multimodal model.

Targets SGLang by default (``http://127.0.0.1:30000/v1``) and stays
compatible with vLLM and Ollama's OpenAI-compatible endpoints:

* Optional ``Authorization: Bearer <LOCAL_LLM_API_KEY>`` header — omitted
  entirely when the key is blank so unauthenticated Ollama works out of the
  box. The key is server-side only and never logged or returned.
* SGLang reasoning behavior: ``reasoning_effort``
  (``"off" | "low" | "high" | "xhigh"``) is passed on ``/chat/completions``.
  If a non-SGLang server rejects it with a 400/422 error (e.g. Ollama), the
  call is automatically retried once WITHOUT ``reasoning_effort``.
* SGLang's native sampling defaults are left untouched — no hardcoded
  ``temperature`` / ``top_p`` overrides.
* ``choices[0].message.reasoning_content`` (collapsible trace for the API
  Inspector drawer) is separated from ``choices[0].message.content``.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Optional

import httpx

from .config import DEFAULT_LLM_MODEL, validate_base_url

DEFAULT_TIMEOUT_SECONDS = 300.0  # vision synthesis can be slow on local GPUs
CONNECTION_TIMEOUT_SECONDS = 10.0


class LLMError(RuntimeError):
    """Chat-completion failure with sanitized detail (never includes secrets)."""

    def __init__(
        self,
        message: str,
        *,
        status: Optional[int] = None,
        detail: Optional[str] = None,
        kind: str = "llm_error",
    ) -> None:
        super().__init__(message)
        self.status = status
        self.detail = detail
        self.kind = kind


@dataclass
class LLMChatResult:
    content: str
    reasoning_content: Optional[str]
    model: str
    latency_ms: int
    finish_reason: Optional[str]
    raw: dict[str, Any]
    reasoning_effort_sent: bool
    retried_without_reasoning: bool = False


class LLMClient:
    def __init__(
        self,
        base_url: str,
        api_key: str = "",
        *,
        model: str = DEFAULT_LLM_MODEL,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self.base_url = validate_base_url(base_url)
        self._api_key = (api_key or "").strip()
        self._model = (model or DEFAULT_LLM_MODEL).strip()
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            timeout=httpx.Timeout(timeout, connect=CONNECTION_TIMEOUT_SECONDS),
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            # Bearer auth only when configured; omitted cleanly for Ollama.
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers

    @staticmethod
    def _extract_content(message: dict[str, Any]) -> str:
        content = message.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts: list[str] = []
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    parts.append(part["text"])
                elif isinstance(part, str):
                    parts.append(part)
            return "\n".join(parts)
        return "" if content is None else str(content)

    async def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        model: Optional[str] = None,
        reasoning_effort: Optional[str] = None,
    ) -> LLMChatResult:
        """POST /chat/completions with optional SGLang ``reasoning_effort``."""
        payload: dict[str, Any] = {"model": model or self._model, "messages": messages}
        effort_sent = reasoning_effort is not None
        if effort_sent:
            payload["reasoning_effort"] = reasoning_effort
        # NOTE: temperature / top_p deliberately NOT set — keep the server's
        # native sampling defaults (SGLang) untouched.

        retried = False
        started = time.monotonic()
        response = await self._client.post(
            "/chat/completions", json=payload, headers=self._headers()
        )
        if response.status_code in (400, 422) and effort_sent:
            # A non-SGLang server (e.g. Ollama) may reject reasoning_effort;
            # retry once without the field.
            payload.pop("reasoning_effort", None)
            effort_sent = False
            retried = True
            response = await self._client.post(
                "/chat/completions", json=payload, headers=self._headers()
            )
        latency_ms = int((time.monotonic() - started) * 1000)

        if response.status_code >= 400:
            detail = ""
            try:
                body = response.json()
                if isinstance(body, dict):
                    error = body.get("error")
                    if isinstance(error, dict):
                        detail = str(error.get("message", ""))[:300]
                    elif error:
                        detail = str(error)[:300]
                    else:
                        detail = str(body.get("detail", ""))[:300]
            except ValueError:
                detail = response.text[:300]
            raise LLMError(
                f"chat completion failed: HTTP {response.status_code}",
                status=response.status_code,
                detail=detail,
                kind="auth_error" if response.status_code in (401, 403) else "llm_error",
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise LLMError("chat completion returned a non-JSON response") from exc
        choices = data.get("choices") if isinstance(data, dict) else None
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise LLMError("chat completion response missing choices[0]")
        message = choices[0].get("message") or {}
        reasoning = message.get("reasoning_content")
        if reasoning is not None and not isinstance(reasoning, str):
            reasoning = str(reasoning)
        return LLMChatResult(
            content=self._extract_content(message),
            reasoning_content=reasoning or None,
            model=str(data.get("model") or payload["model"]),
            latency_ms=latency_ms,
            finish_reason=choices[0].get("finish_reason"),
            raw=data if isinstance(data, dict) else {},
            reasoning_effort_sent=effort_sent,
            retried_without_reasoning=retried,
        )

    async def list_models(self) -> dict[str, Any]:
        """GET /models — used by /api/test-connection for reachability checks."""
        started = time.monotonic()
        try:
            response = await self._client.get("/models", headers=self._headers())
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            return {
                "status": "unreachable",
                "latency_ms": int((time.monotonic() - started) * 1000),
                "models": [],
                "detail": f"{type(exc).__name__}: {str(exc)[:200]}",
            }
        latency_ms = int((time.monotonic() - started) * 1000)
        if response.status_code in (401, 403):
            return {
                "status": "auth_error",
                "latency_ms": latency_ms,
                "models": [],
                "detail": f"HTTP {response.status_code}",
            }
        if not (200 <= response.status_code < 300):
            return {
                "status": "error",
                "latency_ms": latency_ms,
                "models": [],
                "detail": f"HTTP {response.status_code}",
            }
        try:
            data = response.json()
        except ValueError:
            return {
                "status": "error",
                "latency_ms": latency_ms,
                "models": [],
                "detail": "non-JSON response",
            }
        models: list[str] = []
        if isinstance(data, dict):
            raw_models = data.get("data")
            if isinstance(raw_models, list):
                for item in raw_models:
                    if isinstance(item, dict) and item.get("id"):
                        models.append(str(item["id"]))
        return {"status": "ok", "latency_ms": latency_ms, "models": models}
