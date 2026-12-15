"""Live local SGLang verification (no Oxylabs credits burned).

Run with:  GRD_LIVE_TESTS=1 pytest tests/test_live_sglang.py

Uses the endpoint and credentials explicitly supplied through the environment.
1. POST /api/test-connection reaches /v1/models and detects qwen4-35b-a3b.
2. A real chat completion with reasoning_effort="low" works.
3. A real Stage 3 demo-mode run (Pillow mock screenshots -> downscaled JPEG
   vision payload + AI-parsed JSON -> Qwen4 Vision) produces valid structured
   Reality Diff JSON over SSE.
"""

from __future__ import annotations

import json
import os

import httpx
import pytest

from app.config import DEFAULT_LLM_BASE_URL, DEFAULT_LLM_MODEL, Settings
from app.events import parse_sse_stream
from app.llm_client import LLMClient
from app.main import create_app

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        os.environ.get("GRD_LIVE_TESTS") != "1",
        reason="set GRD_LIVE_TESTS=1 to run live SGLang verification",
    ),
]


LIVE_BASE_URL = os.getenv("LOCAL_LLM_BASE_URL", DEFAULT_LLM_BASE_URL)
LIVE_MODEL = os.getenv("LOCAL_LLM_MODEL", DEFAULT_LLM_MODEL)
LIVE_KEY = os.getenv("LOCAL_LLM_API_KEY", "").strip()


@pytest.fixture
def live_settings():
    return Settings(
        oxylabs_web_api_key="",  # demo mode only: zero Oxylabs credits
        local_llm_base_url=LIVE_BASE_URL,
        local_llm_api_key=LIVE_KEY,
        local_llm_model=LIVE_MODEL,
        local_llm_reasoning_effort="low",
        demo_mode=False,
    )


async def test_live_test_connection_detects_model(live_settings):
    app = create_app(settings=live_settings)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver", timeout=60
    ) as client:
        response = await client.post("/api/test-connection")
        assert response.status_code == 200
        body = response.json()
        assert body["llm"]["status"] == "ok", body["llm"]
        assert body["llm"]["model_available"] is True
        assert body["llm"]["model"] == LIVE_MODEL
        assert body["oxylabs"]["status"] == "unconfigured"
        # The bearer token must never leak into responses.
        if LIVE_KEY:
            assert LIVE_KEY not in response.text


async def test_live_chat_with_reasoning_effort_low(live_settings):
    client = LLMClient(LIVE_BASE_URL, LIVE_KEY, model=LIVE_MODEL, timeout=240)
    try:
        result = await client.chat(
            [
                {
                    "role": "user",
                    "content": (
                        'Reply with ONLY this JSON object, nothing else: '
                        '{"divergence_score": 42, "divergence_band": "regional_shift", '
                        '"executive_summary": "live check ok"}'
                    ),
                }
            ],
            reasoning_effort="low",
        )
    finally:
        await client.aclose()
    assert result.reasoning_effort_sent is True
    assert "42" in result.content


async def test_live_stage3_demo_vision_synthesis(live_settings):
    """Real Qwen4 Vision synthesis over demo-mode Stage 3 (downscaled JPEG
    vision payload + AI-parsed JSON), zero Oxylabs credits."""
    app = create_app(settings=live_settings)
    transport = httpx.ASGITransport(app=app)
    url = (
        "/api/diff/stream?query=best+hatchback&stage=3&countries=US,DE,JP"
        "&demo_mode=true&mock_llm=false"
    )
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver", timeout=600
    ) as client:
        async with client.stream("GET", url) as response:
            assert response.status_code == 200
            chunks = [chunk async for chunk in response.aiter_text()]
    raw = "".join(chunks)
    events = parse_sse_stream(raw)
    names = [event["event"] for event in events]
    assert "screenshot_ready" in names
    assert "synthesis_complete" in names
    assert "run_complete" in names

    synth = next(event["data"] for event in events if event["event"] == "synthesis_complete")
    assert synth["mock"] is False, "live LLM synthesis was expected, got mock fallback"
    diff = synth["reality_diff"]
    assert isinstance(diff["divergence_score"], int)
    assert 0 <= diff["divergence_score"] <= 100
    assert diff["divergence_band"] in ("consensus", "regional_shift", "major_split")
    assert diff["per_region"], "expected per_region entries from the live model"
    assert diff["executive_summary"]
    if LIVE_KEY:
        assert LIVE_KEY not in raw
