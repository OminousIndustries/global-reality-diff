"""Qwen4 / SGLang client tests: reasoning_effort handling, auth-header
omission, reasoning_content separation, sampling-default preservation, and
the 400/422 retry-without-reasoning_effort fallback."""

from __future__ import annotations

import json

import httpx
import pytest

from app.llm_client import LLMClient, LLMError
from tests.conftest import DUMMY_LLM_KEY, RecordingTransport, json_response, make_router

BASE = "http://llm.test:30000/v1"


def chat_response(content: str, reasoning: str | None = None, model: str = "qwen4-35b-a3b"):
    message = {"role": "assistant", "content": content}
    if reasoning is not None:
        message["reasoning_content"] = reasoning
    return json_response({"model": model, "choices": [{"message": message, "finish_reason": "stop"}]})


def make_llm(router, *, api_key: str = DUMMY_LLM_KEY, base_url: str = BASE) -> tuple[LLMClient, RecordingTransport]:
    transport = RecordingTransport(router)
    client = LLMClient(base_url, api_key, transport=transport)
    return client, transport


# ---------------------------------------------------------------------------
# reasoning_effort
# ---------------------------------------------------------------------------
async def test_reasoning_effort_passed_in_payload():
    client, transport = make_llm(make_router({"/chat/completions": lambda req: chat_response("ok")}))
    result = await client.chat([{"role": "user", "content": "hi"}], reasoning_effort="low")
    body = transport.payloads[0]
    assert body["reasoning_effort"] == "low"
    assert result.reasoning_effort_sent is True
    assert result.retried_without_reasoning is False


async def test_no_reasoning_effort_key_when_not_requested():
    client, transport = make_llm(make_router({"/chat/completions": lambda req: chat_response("ok")}))
    await client.chat([{"role": "user", "content": "hi"}])
    assert "reasoning_effort" not in transport.payloads[0]


@pytest.mark.parametrize("status", [400, 422])
async def test_rejected_reasoning_effort_retried_without_it(status):
    calls = {"n": 0}

    def router(request):
        calls["n"] += 1
        payload = json.loads(request.content or b"{}")
        if calls["n"] == 1 and "reasoning_effort" in payload:
            return httpx.Response(
                status,
                json={"error": {"message": "Unknown parameter: 'reasoning_effort' (Ollama-style rejection)"}},
            )
        return chat_response("retried answer")

    client, transport = make_llm(make_router({"/chat/completions": router}))
    result = await client.chat([{"role": "user", "content": "hi"}], reasoning_effort="xhigh")
    assert result.retried_without_reasoning is True
    assert result.reasoning_effort_sent is False
    assert result.content == "retried answer"
    assert len(transport.requests) == 2
    assert "reasoning_effort" not in transport.payloads[1]


async def test_400_without_reasoning_effort_is_not_retried():
    calls = {"n": 0}

    def router(request):
        calls["n"] += 1
        return httpx.Response(400, json={"error": {"message": "bad model name"}})

    client, transport = make_llm(make_router({"/chat/completions": router}))
    with pytest.raises(LLMError):
        await client.chat([{"role": "user", "content": "hi"}])
    assert calls["n"] == 1  # nothing to drop from the payload -> no retry


# ---------------------------------------------------------------------------
# Auth header hygiene
# ---------------------------------------------------------------------------
async def test_bearer_header_sent_when_key_configured():
    client, transport = make_llm(make_router({"/chat/completions": lambda req: chat_response("ok")}))
    await client.chat([{"role": "user", "content": "hi"}])
    assert transport.requests[0].headers["Authorization"] == f"Bearer {DUMMY_LLM_KEY}"


async def test_authorization_header_omitted_when_key_blank():
    client, transport = make_llm(
        make_router({"/chat/completions": lambda req: chat_response("ok")}), api_key=""
    )
    await client.chat([{"role": "user", "content": "hi"}])
    assert "authorization" not in transport.requests[0].headers
    assert "Authorization" not in transport.requests[0].headers


# ---------------------------------------------------------------------------
# Sampling defaults + response separation
# ---------------------------------------------------------------------------
async def test_sampling_defaults_not_overridden():
    client, transport = make_llm(make_router({"/chat/completions": lambda req: chat_response("ok")}))
    await client.chat([{"role": "user", "content": "hi"}], reasoning_effort="low")
    body = transport.payloads[0]
    assert "temperature" not in body
    assert "top_p" not in body
    assert "top_k" not in body


async def test_reasoning_content_separated_from_content():
    client, _ = make_llm(
        make_router({"/chat/completions": lambda req: chat_response("FINAL ANSWER", reasoning="THINKING TRACE")})
    )
    result = await client.chat([{"role": "user", "content": "hi"}])
    assert result.content == "FINAL ANSWER"
    assert result.reasoning_content == "THINKING TRACE"


async def test_content_list_parts_joined():
    body = json_response(
        {
            "choices": [
                {"message": {"role": "assistant", "content": [{"type": "text", "text": "part1"}, {"type": "text", "text": "part2"}]}}
            ]
        }
    )
    client, _ = make_llm(make_router({"/chat/completions": lambda req: body}))
    result = await client.chat([{"role": "user", "content": "hi"}])
    assert result.content == "part1\npart2"


async def test_401_raises_auth_error_kind():
    client, _ = make_llm(make_router({"/chat/completions": lambda req: httpx.Response(401, json={"error": {"message": "nope"}})}))
    with pytest.raises(LLMError) as excinfo:
        await client.chat([{"role": "user", "content": "hi"}])
    assert excinfo.value.kind == "auth_error"
    assert excinfo.value.status == 401


# ---------------------------------------------------------------------------
# /models
# ---------------------------------------------------------------------------
async def test_list_models_ok():
    client, transport = make_llm(make_router({"/models": lambda req: json_response({"data": [{"id": "qwen4-35b-a3b"}]})}))
    listing = await client.list_models()
    assert listing["status"] == "ok"
    assert "qwen4-35b-a3b" in listing["models"]
    assert transport.requests[0].headers["Authorization"] == f"Bearer {DUMMY_LLM_KEY}"


async def test_list_models_auth_error_and_unreachable():
    client, _ = make_llm(make_router({"/models": lambda req: httpx.Response(401, json={})}))
    assert (await client.list_models())["status"] == "auth_error"

    def raise_connect(request):
        raise httpx.ConnectError("refused")

    client2, _ = make_llm(make_router({"/models": raise_connect}))
    assert (await client2.list_models())["status"] == "unreachable"


async def test_base_url_normalized_to_v1():
    client, transport = make_llm(make_router({"/models": lambda req: json_response({"data": []})}), base_url="http://llm.test:30000")
    assert client.base_url.endswith("/v1")
    await client.list_models()
    assert transport.requests[0].url.path == "/v1/models"
