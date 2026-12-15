"""Oxylabs client unit/integration tests — mocked HTTP transport + dummy keys.

Covers: exact payloads (no unknown fields), 150s scrape timeout, Bearer auth,
retry rules (408/429/5xx + transport timeouts; never 400/401), RFC 9457 error
formatting, metadata.request_id capture, defensive outline/overview parsing,
screenshot/ai-json parsing variants, per-run URL dedup cache, and concurrent
fault isolation.
"""

from __future__ import annotations

import asyncio
import base64
import json

import httpx
import pytest

from app.oxylabs_client import (
    AI_PARSE_PROMPT,
    MAX_QUERY_LENGTH,
    SCRAPE_TIMEOUT_SECONDS,
    SEARCH_TIMEOUT_SECONDS,
    ApiCounter,
    OxylabsAuthError,
    OxylabsClient,
    OxylabsConfigError,
    OxylabsError,
    OxylabsInputError,
    OxylabsTransportError,
    OxylabsValidationError,
    parse_problem,
    parse_screenshot,
)
from tests.conftest import DUMMY_OXYLABS_KEY, RecordingTransport, json_response, make_router, tiny_png


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def make_client(router, *, key: str = DUMMY_OXYLABS_KEY, counter=None, delays=None):
    async def fake_sleep(seconds: float) -> None:
        if delays is not None:
            delays.append(seconds)

    transport = RecordingTransport(router)
    client = OxylabsClient(
        key,
        transport=transport,
        counter=counter or ApiCounter(),
        sleep=fake_sleep,
    )
    return client, transport


SEARCH_OK = json_response(
    {
        "state": "done",
        "results": [
            {
                "title": "Top result",
                "url": "https://a.test/1",
                "outline": ["First outline line.", "Second outline line."],
                "metadata": {"position": 1},
            }
        ],
        "metadata": {"request_id": "req-abc-123"},
    }
)


# ---------------------------------------------------------------------------
# Exact payloads (no unknown fields)
# ---------------------------------------------------------------------------
async def test_search_payload_is_exactly_documented_fields():
    client, transport = make_client(make_router({"/v1/search": lambda req: SEARCH_OK}))
    await client.search("best hatchback", location="DE", max_results=5)
    body = transport.payloads[0]
    assert set(body.keys()) == {"query", "max_results", "location"}
    assert body == {"query": "best hatchback", "max_results": 5, "location": "DE"}
    assert transport.paths == ["/v1/search"]


async def test_scrape_markdown_payload_is_exactly_documented_fields():
    router = make_router(
        {"/v1/scrape": lambda req: json_response({"results": [{"url": "x", "markdown": "m"}], "metadata": {"request_id": "r1"}})}
    )
    client, transport = make_client(router)
    await client.scrape_markdown("https://a.test/page", location="JP")
    body = transport.payloads[0]
    assert set(body.keys()) == {"url", "location", "output"}
    assert body == {"url": "https://a.test/page", "location": "JP", "output": ["markdown"]}


async def test_scrape_visual_payload_matches_stage3_spec():
    router = make_router(
        {
            "/v1/scrape": lambda req: json_response(
                {
                    "results": [
                        {
                            "url": "https://a.test/page",
                            "screenshot": base64.b64encode(tiny_png(16, 16)).decode(),
                            "json": {"headline": "h"},
                        }
                    ],
                    "metadata": {"request_id": "r2"},
                }
            )
        }
    )
    client, transport = make_client(router)
    await client.scrape_visual("https://a.test/page", location="US")
    body = transport.payloads[0]
    assert set(body.keys()) == {"url", "location", "run_js", "device", "output", "json"}
    assert body["url"] == "https://a.test/page"
    assert body["location"] == "US"
    assert body["run_js"] is True
    assert body["device"] == "desktop"
    assert body["output"] == ["screenshot", "json"]
    assert body["json"] == {"prompt": AI_PARSE_PROMPT}


async def test_screenshot_output_requires_run_js():
    client, transport = make_client(make_router({"/v1/scrape": lambda req: json_response({"results": []})}))
    with pytest.raises(OxylabsInputError):
        await client.scrape("https://a.test/page", output=["screenshot"])  # run_js missing
    assert transport.requests == []  # rejected client-side, no HTTP call


# ---------------------------------------------------------------------------
# Auth header, timeouts, input validation
# ---------------------------------------------------------------------------
async def test_bearer_auth_header_sent():
    client, transport = make_client(make_router({"/v1/search": lambda req: SEARCH_OK}))
    await client.search("q")
    assert transport.requests[0].headers["Authorization"] == f"Bearer {DUMMY_OXYLABS_KEY}"


async def test_missing_key_raises_config_error_without_http():
    client, transport = make_client(make_router({}), key="")
    with pytest.raises(OxylabsConfigError):
        await client.search("q")
    assert transport.requests == []


async def test_scrape_timeout_is_150_seconds_search_is_generous():
    assert SCRAPE_TIMEOUT_SECONDS == 150.0
    assert SEARCH_TIMEOUT_SECONDS >= 30.0
    client, transport = make_client(
        make_router(
            {
                "/v1/search": lambda req: SEARCH_OK,
                "/v1/scrape": lambda req: json_response({"results": [{"markdown": "m"}]}),
            }
        )
    )
    recorded: list[float] = []

    class TimeoutRecorder:
        def __init__(self, inner):
            self.inner = inner

        async def post(self, url, **kwargs):
            recorded.append(kwargs.get("timeout"))
            return await self.inner.post(url, **kwargs)

        async def aclose(self):
            await self.inner.aclose()

    client._client = TimeoutRecorder(client._client)
    await client.search("q", location="US")
    await client.scrape_markdown("https://a.test/p", location="US")
    assert recorded[0] == SEARCH_TIMEOUT_SECONDS
    assert recorded[1] == 150.0


async def test_query_length_and_location_validation():
    client, transport = make_client(make_router({"/v1/search": lambda req: SEARCH_OK}))
    with pytest.raises(OxylabsInputError):
        await client.search("x" * (MAX_QUERY_LENGTH + 1))
    with pytest.raises(OxylabsInputError):
        await client.search("ok", location="USA")
    with pytest.raises(OxylabsInputError):
        await client.search("   ")
    assert transport.requests == []  # all rejected before any HTTP call


async def test_max_results_clamped_to_documented_range():
    client, transport = make_client(make_router({"/v1/search": lambda req: SEARCH_OK}))
    await client.search("q", max_results=50)
    await client.search("q2", max_results=0)
    assert transport.payloads[0]["max_results"] == 20
    assert transport.payloads[1]["max_results"] == 1


# ---------------------------------------------------------------------------
# Retry policy
# ---------------------------------------------------------------------------
async def test_retries_on_408_429_and_5xx_with_backoff_and_jitter():
    delays: list[float] = []
    statuses = iter([429, 503, 200])

    def router(request):
        status = next(statuses)
        if status == 200:
            return SEARCH_OK
        return httpx.Response(status, json={"title": "RETRY_ME", "detail": "transient"})

    client, transport = make_client(make_router({"/v1/search": router}), delays=delays)
    response = await client.search("q")
    assert response.request_id == "req-abc-123"
    assert len(transport.requests) == 3
    assert len(delays) == 2
    # exponential base 0.5s, 1.0s with up to +0.25 jitter
    assert 0.5 <= delays[0] <= 0.75
    assert 1.0 <= delays[1] <= 1.25
    assert client.counter.real_calls == 3


async def test_retries_on_408():
    statuses = iter([408, 200])

    def router(request):
        status = next(statuses)
        return SEARCH_OK if status == 200 else httpx.Response(status, json={"title": "TIMEOUT"})

    client, transport = make_client(make_router({"/v1/search": router}), delays=[])
    await client.search("q")
    assert len(transport.requests) == 2


async def test_retry_exhausted_raises_retriable_error():
    router = make_router({"/v1/search": lambda req: httpx.Response(500, json={"title": "DOWN", "detail": "upstream"})})
    client, transport = make_client(router, delays=[])
    with pytest.raises(OxylabsError) as excinfo:
        await client.search("q")
    assert len(transport.requests) == 3
    assert excinfo.value.status == 500
    assert excinfo.value.retriable is True
    assert excinfo.value.attempts == 3


@pytest.mark.parametrize("status", [400, 401])
async def test_no_retry_on_400_or_401(status):
    router = make_router(
        {
            "/v1/search": lambda req: httpx.Response(
                status,
                json={
                    "status": status,
                    "title": "VALIDATION_ERROR" if status == 400 else "UNAUTHORIZED",
                    "detail": "bad field" if status == 400 else "key rejected",
                    "errors": [{"pointer": "#/max_results", "detail": "too big"}] if status == 400 else [],
                    "metadata": {"request_id": "req-err-9"},
                },
            )
        }
    )
    client, transport = make_client(router, delays=[])
    error_type = OxylabsValidationError if status == 400 else OxylabsAuthError
    with pytest.raises(error_type) as excinfo:
        await client.search("q")
    assert len(transport.requests) == 1  # never retried
    assert excinfo.value.status == status
    assert excinfo.value.request_id == "req-err-9"
    if status == 400:
        assert excinfo.value.errors[0]["pointer"] == "#/max_results"
        assert "max_results" in str(excinfo.value)


async def test_transport_timeout_retried_then_succeeds():
    attempts = {"n": 0}

    def router(request):
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise httpx.ConnectTimeout("connect timed out")
        return SEARCH_OK

    client, transport = make_client(make_router({"/v1/search": router}), delays=[])
    response = await client.search("q")
    assert response.request_id == "req-abc-123"
    assert len(transport.requests) == 3


async def test_transport_timeout_exhausted_raises_transport_error():
    def router(request):
        raise httpx.ReadTimeout("read timed out")

    client, transport = make_client(make_router({"/v1/search": router}), delays=[])
    with pytest.raises(OxylabsTransportError):
        await client.search("q")
    assert len(transport.requests) == 3


# ---------------------------------------------------------------------------
# Defensive parsing
# ---------------------------------------------------------------------------
async def test_request_id_captured_on_success():
    client, _ = make_client(make_router({"/v1/search": lambda req: SEARCH_OK}))
    response = await client.search("q")
    assert response.request_id == "req-abc-123"


async def test_outline_list_parsed_as_snippet():
    body = {
        "results": [{"title": "T", "url": "u", "outline": ["Line one.", "Line two."]}],
        "metadata": {"request_id": "r"},
    }
    client, _ = make_client(make_router({"/v1/search": lambda req: json_response(body)}))
    response = await client.search("q")
    assert response.results[0].snippet == "Line one. Line two."
    assert response.results[0].position is None or response.results[0].position == 1


async def test_overview_and_snippet_fallbacks():
    body = {
        "results": [
            {"title": "A", "url": "a", "overview": "Overview text."},
            {"title": "B", "url": "b", "snippet": "Snippet text."},
            {"title": "C", "url": "c"},
        ],
        "metadata": {"request_id": "r"},
    }
    client, _ = make_client(make_router({"/v1/search": lambda req: json_response(body)}))
    response = await client.search("q")
    assert response.results[0].snippet == "Overview text."
    assert response.results[1].snippet == "Snippet text."
    assert response.results[2].snippet == ""


async def test_malformed_results_do_not_crash_parser():
    body = {"results": [None, "junk", {"title": 5, "url": None}, {"title": "ok", "url": "u", "metadata": {"position": "3"}}]}
    client, _ = make_client(make_router({"/v1/search": lambda req: json_response(body)}))
    response = await client.search("q")
    assert len(response.results) == 2
    assert response.results[-1].title == "ok"
    assert response.results[-1].position == 3


@pytest.mark.parametrize(
    "value,expected",
    [
        (lambda: base64.b64encode(tiny_png(8, 8)).decode(), 8),
        (lambda: "data:image/png;base64," + base64.b64encode(tiny_png(8, 8)).decode(), 8),
        (lambda: {"content": base64.b64encode(tiny_png(8, 8)).decode()}, 8),
        (lambda: {"screenshot": {"base64": base64.b64encode(tiny_png(8, 8)).decode()}}, 8),
        (lambda: tiny_png(8, 8), 8),
    ],
)
def test_screenshot_parsing_variants(value, expected):
    data = value()
    parsed = parse_screenshot(data)
    assert parsed is not None
    assert len(parsed) > 0
    assert parse_screenshot(None) is None
    assert parse_screenshot("not-valid-base64!!!") is None


async def test_ai_json_dict_and_string_forms():
    png_b64 = base64.b64encode(tiny_png(8, 8)).decode()

    async def run(json_value):
        body = {"results": [{"screenshot": png_b64, "json": json_value}]}
        client, _ = make_client(make_router({"/v1/scrape": lambda req: json_response(body)}))
        return await client.scrape_visual("https://a.test/p", location="US")

    direct = await run({"headline": "H", "prices": ["1"]})
    assert direct.ai_json == {"headline": "H", "prices": ["1"]}
    as_string = await run(json.dumps({"headline": "S"}))
    assert as_string.ai_json == {"headline": "S"}
    fenced = await run("```json\n{\"headline\": \"F\"}\n```")
    assert fenced.ai_json == {"headline": "F"}


async def test_success_is_any_2xx():
    client, _ = make_client(make_router({"/v1/search": lambda req: json_response({"results": [], "metadata": {"request_id": "r"}}, status=201)}))
    response = await client.search("q")
    assert response.http_status == 201
    assert response.results == []


# ---------------------------------------------------------------------------
# Caching + concurrency
# ---------------------------------------------------------------------------
async def test_scrape_url_dedup_cache_per_run():
    router = make_router(
        {"/v1/scrape": lambda req: json_response({"results": [{"url": "https://a.test/p", "markdown": "m"}]})}
    )
    client, transport = make_client(router)
    first = await client.scrape_markdown("https://a.test/p", location="US")
    second = await client.scrape_markdown("https://a.test/p", location="US")
    assert len(transport.requests) == 1  # duplicate URL not re-scraped
    assert second.cached is True
    assert first.cached is False
    assert client.counter.real_calls == 1
    # A different location is a different cache entry.
    await client.scrape_markdown("https://a.test/p", location="DE")
    assert len(transport.requests) == 2


async def test_search_cache_dedup():
    client, transport = make_client(make_router({"/v1/search": lambda req: SEARCH_OK}))
    await client.search("q", location="US")
    await client.search("q", location="US")
    assert len(transport.requests) == 1


async def test_concurrent_fault_isolation():
    def router(request):
        body = json.loads(request.content or b"{}")
        if "bad" in body.get("url", ""):
            return httpx.Response(500, json={"title": "DOWN"})
        return json_response({"results": [{"url": body.get("url"), "markdown": "ok"}]})

    client, _ = make_client(make_router({"/v1/scrape": router}), delays=[])
    urls = ["https://good1.test/a", "https://bad.test/b", "https://good2.test/c"]
    outcomes = await asyncio.gather(
        *(client.scrape_markdown(url, location="US") for url in urls),
        return_exceptions=True,
    )
    assert hasattr(outcomes[0], "markdown")
    assert isinstance(outcomes[1], OxylabsError)
    assert hasattr(outcomes[2], "markdown")
