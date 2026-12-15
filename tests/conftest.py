"""Shared pytest fixtures and helpers.

Every test in this suite uses EXPLICIT DUMMY keys — never real credentials.
"""

from __future__ import annotations

import base64
import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Optional

import httpx
import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import Settings  # noqa: E402
from app.main import create_app  # noqa: E402

# Explicit dummy keys for tests (per Oxylabs integration checklist:
# "Tests set a dummy key of their own, so a failing assertion prints that
# and never the real one").
DUMMY_OXYLABS_KEY = "oxlabs-dummy-key-NEVER-REAL-000000000000"
DUMMY_LLM_KEY = "llm-dummy-key-NEVER-REAL-111111111111"



def make_settings(**overrides: Any) -> Settings:
    defaults: dict[str, Any] = dict(
        oxylabs_web_api_key=DUMMY_OXYLABS_KEY,
        local_llm_base_url="http://llm.test:30000/v1",
        local_llm_api_key=DUMMY_LLM_KEY,
        local_llm_model="qwen4-35b-a3b",
        local_llm_reasoning_effort="low",
        demo_mode=False,
    )
    defaults.update(overrides)
    return Settings(**defaults)


def tiny_png(width: int = 64, height: int = 40, color=(200, 30, 30)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buffer, format="PNG")
    return buffer.getvalue()


class RecordingTransport(httpx.MockTransport):
    """httpx.MockTransport that records every request for assertions."""

    def __init__(self, router: Callable[[httpx.Request], Any]):
        super().__init__(router)
        self.requests: list[httpx.Request] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return await super().handle_async_request(request)

    @property
    def payloads(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for request in self.requests:
            try:
                out.append(json.loads(request.content or b"{}"))
            except ValueError:
                out.append({})
        return out

    @property
    def paths(self) -> list[str]:
        return [request.url.path for request in self.requests]


def json_response(payload: Any, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json=payload)


def make_router(
    routes: dict[str, Callable[[httpx.Request], Any]],
    *,
    default_status: int = 404,
) -> Callable[[httpx.Request], Any]:
    def router(request: httpx.Request) -> Any:
        path = request.url.path
        for prefix, handler in routes.items():
            if path == prefix or path.startswith(prefix) or path.endswith(prefix):
                return handler(request)
        return httpx.Response(
            default_status, json={"title": "NOT_FOUND", "detail": f"no route for {path}"}
        )

    return router


# ---------------------------------------------------------------------------
# Default mock backends (real-mode tests)
# ---------------------------------------------------------------------------
def default_oxylabs_router(request: httpx.Request) -> Any:
    path = request.url.path
    if path.endswith("/v1/search"):
        results = [
            {
                "title": f"Result {i + 1} for the query",
                "url": f"https://example{i + 1}.test/page-{i + 1}",
                "outline": [f"Snippet line {i + 1}: informative context."],
                "metadata": {"position": i + 1},
            }
            for i in range(5)
        ]
        return json_response(
            {
                "state": "done",
                "results": results,
                "metadata": {"timestamp": 1787431568, "request_id": "req-search-001"},
            }
        )
    if path.endswith("/v1/scrape"):
        payload = json.loads(request.content or b"{}")
        outputs = payload.get("output", [])
        result: dict[str, Any] = {"url": payload.get("url", "https://final.test/page")}
        if "markdown" in outputs:
            result["markdown"] = "# Page heading\n\nBody paragraph. " * 40
        if "screenshot" in outputs:
            result["screenshot"] = base64.b64encode(tiny_png(320, 200)).decode("ascii")
        if "json" in outputs:
            result["json"] = {"headline": "Parsed headline", "sentiment": "mixed"}
        return json_response(
            {"state": "done", "results": [result], "metadata": {"request_id": "req-scrape-001"}}
        )
    if path.endswith("/v1/scrapers"):
        return json_response({"scrapers": []})
    return httpx.Response(404, json={"title": "NOT_FOUND"})


MOCK_DIFF: dict[str, Any] = {
    "divergence_score": 47,
    "divergence_band": "regional_shift",
    "executive_summary": "Mocked synthesis summary for tests.",
    "global_consensus": [
        {
            "point": "Shared consensus point",
            "supporting_regions": ["US", "DE", "JP"],
            "evidence_urls": ["https://example1.test/page-1"],
        }
    ],
    "regional_blind_spots": [
        {
            "point": "Region-only angle",
            "regions": ["JP"],
            "why_it_matters": "Only one market sees this.",
            "source_urls": ["https://example3.test/page-3"],
        }
    ],
    "per_region": [
        {
            "country_code": code,
            "country_name": code,
            "sentiment": "mixed",
            "headline_framing": f"{code} headline framing",
            "translated_takeaways": ["takeaway"],
            "key_entities": ["entity"],
            "prices_or_specs": ["spec"],
            "ai_parsed_fields": {},
            "sources": [{"url": "https://example1.test/page-1", "title": "Source"}],
        }
        for code in ("US", "DE", "JP", "AU", "BR")
    ],
    "visual_comparison": {
        "overall": "Visuals diverge by currency and language.",
        "per_region": [
            {
                "country_code": code,
                "layout": "grid",
                "imagery": "local hero",
                "brands_products": "local brands",
                "pricing_currency": "local currency",
                "localization": "fully localized",
                "tone": "measured",
            }
            for code in ("US", "DE", "JP", "AU", "BR")
        ],
    },
}


def default_llm_router(request: httpx.Request) -> Any:
    path = request.url.path
    if path.endswith("/models"):
        return json_response({"data": [{"id": "qwen4-35b-a3b"}, {"id": "other-model"}]})
    if path.endswith("/chat/completions"):
        payload = json.loads(request.content or b"{}")
        return json_response(
            {
                "model": payload.get("model", "qwen4-35b-a3b"),
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(MOCK_DIFF),
                            "reasoning_content": "Reasoning trace: comparing regions...",
                        },
                        "finish_reason": "stop",
                    }
                ],
            }
        )
    return httpx.Response(404, json={"error": {"message": "not found"}})


# ---------------------------------------------------------------------------
# App/client bundle
# ---------------------------------------------------------------------------
def build_client(
    *,
    settings: Optional[Settings] = None,
    oxylabs_router: Optional[Callable[[httpx.Request], Any]] = None,
    llm_router: Optional[Callable[[httpx.Request], Any]] = None,
) -> SimpleNamespace:
    """Create an app with dummy-key settings + recording mock transports."""
    settings = settings if settings is not None else make_settings()
    oxylabs = RecordingTransport(oxylabs_router or default_oxylabs_router)
    llm = RecordingTransport(llm_router or default_llm_router)
    app = create_app(settings=settings, oxylabs_transport=oxylabs, llm_transport=llm)
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    )
    return SimpleNamespace(
        app=app, client=client, oxylabs=oxylabs, llm=llm, settings=settings
    )


async def consume_sse(
    client: httpx.AsyncClient, url: str, *, timeout: float = 120.0
) -> tuple[list[dict[str, Any]], str]:
    """Stream an SSE endpoint to completion; return (parsed_events, raw_text)."""
    chunks: list[str] = []
    async with client.stream("GET", url, timeout=timeout) as response:
        assert response.status_code == 200
        async for chunk in response.aiter_text():
            chunks.append(chunk)
    raw = "".join(chunks)
    from app.events import parse_sse_stream

    return parse_sse_stream(raw), raw


def events_of(events: list[dict[str, Any]], name: str) -> list[dict[str, Any]]:
    return [event for event in events if event["event"] == name]
