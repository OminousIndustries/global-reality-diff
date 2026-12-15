"""FastAPI + SSE pipeline tests across Stages 0-3, endpoint behavior, and
strict secret hygiene (dummy keys only — never real credentials)."""

from __future__ import annotations

import io
import json
import logging

import httpx
import pytest
from PIL import Image

import app.pipeline as pipeline_module
from app.events import (
    EV_API_COUNTER,
    EV_INSPECTOR_EVENT,
    EV_REGION_STATUS,
    EV_RUN_COMPLETE,
    EV_RUN_ERROR,
    EV_RUN_STARTED,
    EV_SCREENSHOT_READY,
    EV_SYNTHESIS_COMPLETE,
    EV_SYNTHESIS_STARTED,
)
from tests.conftest import (
    DUMMY_LLM_KEY,
    DUMMY_OXYLABS_KEY,
    build_client,
    consume_sse,
    events_of,
    json_response,
    make_router,
)

DDG_HTML_SAMPLE = """
<html><body>
<div class="result"><a rel="nofollow" class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fone">First <b>result</b></a><a class="result__snippet" href="#">Snippet one.</a></div>
<div class="result"><a rel="nofollow" class="result__a" href="https://example.org/two">Second result</a><a class="result__snippet" href="#">Snippet two.</a></div>
</body></html>
"""


@pytest.fixture
def hermetic_direct_http(monkeypatch):
    """Replace direct (non-Oxylabs) HTTP traffic with a mock transport so
    baseline/probe code paths are exercised without touching the network."""

    def factory(timeout: float) -> httpx.AsyncClient:
        def router(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                return httpx.Response(200, text=DDG_HTML_SAMPLE)
            host = request.url.host
            if isinstance(host, bytes):
                host = host.decode()
            if "example.org" in host:
                return httpx.Response(403, text="blocked by bot protection")
            return httpx.Response(200, content=b"<html><body>" + b"x" * 5000 + b"</body></html>")

        return httpx.AsyncClient(transport=httpx.MockTransport(router), timeout=timeout)

    monkeypatch.setattr(pipeline_module, "_direct_http_client", factory)


# ---------------------------------------------------------------------------
# /api/config, /api/settings, /api/test-connection, counter
# ---------------------------------------------------------------------------
async def test_config_endpoint_shape_and_secret_hygiene():
    bundle = build_client()
    response = await bundle.client.get("/api/config")
    assert response.status_code == 200
    body = response.json()
    assert body["preset_queries"] == [
        "best hatchback",
        "Chinese EVs reliability",
        "best compact phone 2026",
        "Is AI in a bubble?",
    ]
    assert body["default_countries"] == ["US", "DE", "JP", "AU", "BR"]
    assert body["settings"]["oxylabs_configured"] is True
    assert body["settings"]["local_llm_api_key_configured"] is True
    assert body["counter"] == {"oxylabs_real_calls": 0, "oxylabs_simulated_calls": 0}
    us = next(c for c in body["countries"] if c["code"] == "US")
    assert us["lat"] == pytest.approx(40.7128) and us["lon"] == pytest.approx(-74.0060)
    assert body["origin"]["lat"] and body["origin"]["lon"]
    assert len(body["stages"]) == 4
    # Secrets never appear in the response body.
    assert DUMMY_OXYLABS_KEY not in response.text
    assert DUMMY_LLM_KEY not in response.text
    assert "OXYLABS_WEB_API_KEY" not in json.dumps(body["settings"])
    await bundle.client.aclose()


async def test_settings_update_live_and_validation():
    from tests.conftest import make_settings
    bundle = build_client(settings=make_settings(local_llm_api_key=""))
    response = await bundle.client.post(
        "/api/settings",
        json={
            "local_llm_model": "qwen4-35b-a3b-fp8",
            "local_llm_reasoning_effort": "high",
            "demo_mode": True,
            "local_llm_base_url": "http://other.test:8000",
        },
    )
    assert response.status_code == 200
    assert response.json()["settings"]["local_llm_model"] == "qwen4-35b-a3b-fp8"
    assert response.json()["settings"]["local_llm_reasoning_effort"] == "high"
    assert response.json()["settings"]["demo_mode"] is True
    # base url normalized to /v1
    assert response.json()["settings"]["local_llm_base_url"] == "http://other.test:8000/v1"

    config = (await bundle.client.get("/api/config")).json()
    assert config["settings"]["local_llm_model"] == "qwen4-35b-a3b-fp8"

    bad = await bundle.client.post("/api/settings", json={"local_llm_reasoning_effort": "ultra"})
    assert bad.status_code == 422
    bad_url = await bundle.client.post("/api/settings", json={"local_llm_base_url": "not-a-url"})
    assert bad_url.status_code == 422
    # Secrets are not updatable/returnable here.
    assert "oxylabs_web_api_key" not in response.text
    await bundle.client.aclose()


async def test_test_connection_ok_and_hygiene():
    bundle = build_client()
    response = await bundle.client.post("/api/test-connection")
    assert response.status_code == 200
    body = response.json()
    assert body["llm"]["status"] == "ok"
    assert body["llm"]["model_available"] is True
    assert body["oxylabs"]["status"] == "ok"
    assert DUMMY_OXYLABS_KEY not in response.text
    assert DUMMY_LLM_KEY not in response.text
    await bundle.client.aclose()


async def test_test_connection_unauthorized_and_unconfigured():
    from tests.conftest import make_settings

    unauthorized = build_client(
        oxylabs_router=make_router(
            {"/v1/scrapers": lambda req: httpx.Response(401, json={"title": "UNAUTHORIZED"})}
        )
    )
    body = (await unauthorized.client.post("/api/test-connection")).json()
    assert body["oxylabs"]["status"] == "unauthorized"

    unconfigured = build_client(settings=make_settings(oxylabs_web_api_key=""))
    body2 = (await unconfigured.client.post("/api/test-connection")).json()
    assert body2["oxylabs"]["status"] == "unconfigured"
    assert DUMMY_OXYLABS_KEY not in json.dumps(body2)
    await unconfigured.client.aclose()
    await unauthorized.client.aclose()


async def test_reset_counter_endpoint():
    bundle = build_client()
    await bundle.client.get("/api/config")
    # Burn some (mocked) real calls through a demo-free stage-1 run.
    events, _ = await consume_sse(
        bundle.client, "/api/diff/stream?query=test&stage=1&mock_llm=true"
    )
    assert events_of(events, EV_API_COUNTER)
    counter_before = (await bundle.client.get("/api/config")).json()["counter"]
    assert counter_before["oxylabs_real_calls"] >= 1
    reset = await bundle.client.post("/api/session/reset-counter")
    assert reset.json()["counter"] == {"oxylabs_real_calls": 0, "oxylabs_simulated_calls": 0}
    await bundle.client.aclose()


# ---------------------------------------------------------------------------
# SSE validation
# ---------------------------------------------------------------------------
async def test_stream_validation_errors():
    bundle = build_client()
    assert (await bundle.client.get("/api/diff/stream")).status_code == 400
    assert (await bundle.client.get("/api/diff/stream?query=x&stage=7")).status_code == 400
    assert (await bundle.client.get("/api/diff/stream?query=x&stage=abc")).status_code == 400
    assert (
        await bundle.client.get("/api/diff/stream?query=x&countries=XX,US")
    ).status_code == 400
    await bundle.client.aclose()


async def test_stream_requires_oxylabs_when_not_demo_and_unconfigured(hermetic_direct_http):
    from tests.conftest import make_settings

    bundle = build_client(settings=make_settings(oxylabs_web_api_key=""))
    response = await bundle.client.get("/api/diff/stream?query=x&stage=1")
    assert response.status_code == 400
    assert "demo_mode" in response.json()["detail"]
    # Stage 0 needs no Oxylabs at all.
    assert (await bundle.client.get("/api/diff/stream?query=x&stage=0&mock_llm=true")).status_code == 200
    await bundle.client.aclose()


# ---------------------------------------------------------------------------
# Demo-mode stage flows
# ---------------------------------------------------------------------------
async def test_demo_stage1_full_event_flow():
    bundle = build_client()
    events, raw = await consume_sse(
        bundle.client, "/api/diff/stream?query=best+hatchback&stage=1&demo_mode=true&mock_llm=true"
    )
    names = [event["event"] for event in events]
    assert names[0] == EV_RUN_STARTED
    assert names[-1] == EV_RUN_COMPLETE
    assert EV_SYNTHESIS_STARTED in names and EV_SYNTHESIS_COMPLETE in names
    assert names.index(EV_SYNTHESIS_STARTED) < names.index(EV_SYNTHESIS_COMPLETE)

    started = events_of(events, EV_RUN_STARTED)[0]["data"]
    assert started["countries"] == ["US", "DE", "JP", "AU", "BR"]
    assert started["demo_mode"] is True

    statuses = events_of(events, EV_REGION_STATUS)
    queued = [s for s in statuses if s["data"]["status"] == "QUEUED"]
    searching = [s for s in statuses if s["data"]["status"] == "SEARCHING"]
    done = [s for s in statuses if s["data"]["status"] == "DONE"]
    assert len(queued) == 5 and len(searching) == 5 and len(done) == 5
    assert all(s["data"]["http_status"] == 200 for s in done)

    # Demo calls tracked separately from real calls.
    counters = events_of(events, EV_API_COUNTER)
    assert counters[-1]["data"]["oxylabs_real_calls"] == 0
    assert counters[-1]["data"]["oxylabs_simulated_calls"] >= 5

    synth = events_of(events, EV_SYNTHESIS_COMPLETE)[0]["data"]
    diff = synth["reality_diff"]
    assert isinstance(diff["divergence_score"], int)
    assert 0 <= diff["divergence_score"] <= 100
    assert diff["divergence_band"] in ("consensus", "regional_shift", "major_split")
    assert {region["country_code"] for region in diff["per_region"]} == {"US", "DE", "JP", "AU", "BR"}
    assert synth["mock"] is True

    # Secret hygiene inside the stream.
    assert DUMMY_OXYLABS_KEY not in raw and DUMMY_LLM_KEY not in raw
    for inspector in events_of(events, EV_INSPECTOR_EVENT):
        request = inspector["data"].get("request", {})
        assert "Authorization" not in request
        assert "authorization" not in request
    await bundle.client.aclose()


async def test_demo_stage2_markdown_stats_and_probe(monkeypatch):
    def forbid_network(*args, **kwargs):
        pytest.fail("demo mode attempted a direct request")

    monkeypatch.setattr(pipeline_module, "_direct_http_client", forbid_network)
    bundle = build_client()
    events, raw = await consume_sse(
        bundle.client, "/api/diff/stream?query=best+compact+phone+2026&stage=2&demo_mode=true&mock_llm=true"
    )
    inspectors = events_of(events, EV_INSPECTOR_EVENT)
    scrapes = [
        i for i in inspectors
        if i["data"].get("kind") == "oxylabs"
        and i["data"]["stage"] == 2
        and i["data"].get("endpoint") == "/v1/scrape"
    ]
    assert scrapes, "expected Stage 2 scrape inspector events"
    assert all(i["data"]["markdown_bytes"] > 0 for i in scrapes)
    probes = [i for i in inspectors if i["data"].get("kind") == "raw_html_probe"]
    assert probes, "expected simulated HTML probe events"
    assert all(i["data"]["endpoint"] == "local fixture" for i in probes)
    assert probes[0]["data"]["html_bytes"] and probes[0]["data"]["html_bytes"] > 0
    stats = [i for i in inspectors if i["data"].get("kind") == "markdown_stats"]
    assert stats
    doc = stats[0]["data"]["documents"][0]
    assert doc["reduction_pct"] is not None and doc["reduction_pct"] > 0
    assert DUMMY_OXYLABS_KEY not in raw
    await bundle.client.aclose()


async def test_demo_stage3_screenshots_full_res_and_vision_downscale():
    bundle = build_client()
    events, raw = await consume_sse(
        bundle.client,
        "/api/diff/stream?query=best+hatchback&stage=3&countries=US,DE,JP&demo_mode=true&mock_llm=true",
    )
    shots = events_of(events, EV_SCREENSHOT_READY)
    assert len(shots) == 3
    run_id = shots[0]["data"]["run_id"]
    for shot in shots:
        data = shot["data"]
        assert data["image_url"] == f"/api/runs/{run_id}/screenshots/{data['country']}"
        assert (data["width"], data["height"]) == (1600, 1000)  # full-res mockup
        assert data["vision_width"] <= 1280  # vision payload downscaled
        assert data["vision_width"] < data["width"]
        assert data["ai_parsed"] and "headline" in data["ai_parsed"]
        # Full-resolution PNG served untouched for the browser.
        response = await bundle.client.get(data["image_url"])
        assert response.status_code == 200
        assert response.headers["content-type"] == "image/png"
        assert len(response.content) == data["bytes"]
        with Image.open(io.BytesIO(response.content)) as im:
            assert im.format == "PNG"
            assert im.size == (1600, 1000)

    synth = events_of(events, EV_SYNTHESIS_COMPLETE)[0]["data"]
    assert synth["reality_diff"]["visual_comparison"] is not None
    assert synth["mock"] is True
    assert DUMMY_OXYLABS_KEY not in raw and DUMMY_LLM_KEY not in raw
    await bundle.client.aclose()


async def test_demo_stage3_with_mocked_live_llm_shape():
    bundle = build_client()
    events, _ = await consume_sse(
        bundle.client,
        "/api/diff/stream?query=best+hatchback&stage=3&countries=US,DE&demo_mode=true&mock_llm=false",
    )
    synth = events_of(events, EV_SYNTHESIS_COMPLETE)[0]["data"]
    assert synth["mock"] is False
    assert synth["model"] == "qwen4-35b-a3b"
    assert synth["reasoning_content"]  # reasoning trace separated & surfaced
    assert synth["reality_diff"]["visual_comparison"] is not None
    llm_requests = [r for r in bundle.llm.requests if r.url.path == "/v1/chat/completions"]
    assert llm_requests
    payload = json.loads(llm_requests[0].content)
    assert payload["reasoning_effort"] == "low"
    # Multimodal payload: text + downscaled JPEG data URIs only.
    user_content = payload["messages"][1]["content"]
    assert isinstance(user_content, list)
    image_parts = [p for p in user_content if p.get("type") == "image_url"]
    assert len(image_parts) == 2
    for part in image_parts:
        assert part["image_url"]["url"].startswith("data:image/jpeg;base64,")
    await bundle.client.aclose()


async def test_demo_stage0_baseline_flow():
    bundle = build_client()
    events, raw = await consume_sse(
        bundle.client, "/api/diff/stream?query=Is+AI+in+a+bubble%3F&stage=0&demo_mode=true&mock_llm=true"
    )
    baseline_inspector = [
        i for i in events_of(events, EV_INSPECTOR_EVENT) if i["data"].get("kind") == "baseline"
    ]
    assert baseline_inspector
    assert baseline_inspector[0]["data"]["blocked_fetches"] >= 1
    assert baseline_inspector[0]["data"]["js_shell_fetches"] >= 1
    statuses = events_of(events, EV_REGION_STATUS)
    assert any(s["data"]["country"] == "LOCAL" and s["data"]["status"] == "DONE" for s in statuses)
    synth = events_of(events, EV_SYNTHESIS_COMPLETE)[0]["data"]
    assert synth["reality_diff"]["per_region"][0]["country_code"] == "LOCAL"
    await bundle.client.aclose()


async def test_post_stream_variant():
    bundle = build_client()
    async with bundle.client.stream(
        "POST",
        "/api/diff/stream",
        json={"query": "Chinese EVs reliability", "stage": 1, "demo_mode": True, "mock_llm": True},
        timeout=120,
    ) as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        raw = "".join([chunk async for chunk in response.aiter_text()])
    from app.events import parse_sse_stream

    events = parse_sse_stream(raw)
    assert events_of(events, EV_RUN_COMPLETE)
    await bundle.client.aclose()


# ---------------------------------------------------------------------------
# Real (mocked-transport) mode: counters, isolation, stage 0/2 probes
# ---------------------------------------------------------------------------
async def test_real_mode_stage1_counts_and_inspector_events():
    bundle = build_client()
    events, raw = await consume_sse(
        bundle.client, "/api/diff/stream?query=best+hatchback&stage=1&mock_llm=true"
    )
    searches = [r for r in bundle.oxylabs.requests if r.url.path == "/v1/search"]
    assert len(searches) == 5  # one per country, no duplicates
    counters = events_of(events, EV_API_COUNTER)
    assert counters[-1]["data"]["oxylabs_real_calls"] == 5
    assert counters[-1]["data"]["oxylabs_simulated_calls"] == 0
    inspectors = [
        i for i in events_of(events, EV_INSPECTOR_EVENT) if i["data"].get("endpoint") == "/v1/search"
    ]
    assert len(inspectors) == 5
    assert all(i["data"]["request_id"] for i in inspectors)
    assert all(
        i["data"]["request"] == {"query": "best hatchback", "max_results": 8, "location": i["data"]["request"]["location"]}
        for i in inspectors
    )
    await bundle.client.aclose()


async def test_real_mode_country_failure_isolation():
    def router(request):
        body = json.loads(request.content or b"{}")
        location = body.get("location")
        if location == "JP":
            return httpx.Response(500, json={"title": "DOWN", "detail": "upstream"})
        if location == "DE":
            return httpx.Response(401, json={"title": "UNAUTHORIZED", "detail": "key rejected"})
        return json_response(
            {"results": [{"title": "T", "url": "https://x.test/1", "outline": ["s"]}], "metadata": {"request_id": "r"}}
        )

    bundle = build_client(oxylabs_router=make_router({"/v1/search": router}))
    events, raw = await consume_sse(
        bundle.client, "/api/diff/stream?query=q&stage=1&mock_llm=true"
    )
    statuses = {s["data"]["country"]: s["data"]["status"] for s in events_of(events, EV_REGION_STATUS) if s["data"]["status"] in ("DONE", "ERROR", "BLOCKED")}
    assert statuses["JP"] == "ERROR"
    assert statuses["DE"] == "BLOCKED"
    assert statuses["US"] == "DONE" and statuses["AU"] == "DONE" and statuses["BR"] == "DONE"
    # Run still completes (fault isolation) and surfaces a synthesis.
    assert events_of(events, EV_RUN_COMPLETE)
    assert events_of(events, EV_SYNTHESIS_COMPLETE)
    assert not events_of(events, EV_RUN_ERROR)
    await bundle.client.aclose()


async def test_real_mode_stage0_ddg_baseline(hermetic_direct_http):
    bundle = build_client()
    events, raw = await consume_sse(
        bundle.client, "/api/diff/stream?query=test+query&stage=0&mock_llm=true"
    )
    inspectors = [
        i for i in events_of(events, EV_INSPECTOR_EVENT) if i["data"].get("kind") == "baseline"
    ]
    assert inspectors
    data = inspectors[0]["data"]
    assert data["result_count"] == 2  # parsed from mocked DDG HTML
    assert data["blocked_fetches"] == 1  # example.org -> 403
    await bundle.client.aclose()


async def test_real_mode_stage2_probe_reduction(hermetic_direct_http):
    bundle = build_client()
    events, raw = await consume_sse(
        bundle.client, "/api/diff/stream?query=q&stage=2&mock_llm=true"
    )
    stats = [i for i in events_of(events, EV_INSPECTOR_EVENT) if i["data"].get("kind") == "markdown_stats"]
    assert stats
    # Oxylabs payloads stayed exactly per spec even with probes running.
    scrape_bodies = [p for p in bundle.oxylabs.payloads if p.get("output") == ["markdown"]]
    assert scrape_bodies
    for body in scrape_bodies:
        assert set(body.keys()) == {"url", "location", "output"}
    await bundle.client.aclose()


# ---------------------------------------------------------------------------
# Misc surface
# ---------------------------------------------------------------------------
async def test_screenshot_404_for_unknown_run():
    bundle = build_client()
    response = await bundle.client.get("/api/runs/run_nope/screenshots/US")
    assert response.status_code == 404
    await bundle.client.aclose()


async def test_static_frontend_placeholder_mounted():
    bundle = build_client()
    response = await bundle.client.get("/")
    assert response.status_code == 200
    assert "Global Reality Diff" in response.text
    css = await bundle.client.get("/styles.css")
    assert css.status_code == 200
    js = await bundle.client.get("/app.js")
    assert js.status_code == 200
    await bundle.client.aclose()


async def test_no_secrets_in_logs_during_full_demo_run(caplog):
    caplog.set_level(logging.DEBUG)
    bundle = build_client()
    events, raw = await consume_sse(
        bundle.client,
        "/api/diff/stream?query=best+hatchback&stage=3&countries=US,DE,JP,AU,BR&demo_mode=true&mock_llm=false",
    )
    assert events_of(events, EV_RUN_COMPLETE)
    assert DUMMY_OXYLABS_KEY not in caplog.text
    assert DUMMY_LLM_KEY not in caplog.text
    assert DUMMY_OXYLABS_KEY not in raw and DUMMY_LLM_KEY not in raw
    await bundle.client.aclose()


async def test_protects_configured_model_key():
    bundle = build_client()
    async with bundle.client as client:
        original = bundle.settings.local_llm_base_url
        for url in ("https://other.test/v1", "http://user@llm.test", "http://llm.test/?token=dummy"):
            response = await client.post("/api/settings", json={"local_llm_base_url": url})
            assert response.status_code == 422
            assert bundle.settings.local_llm_base_url == original
            assert DUMMY_LLM_KEY not in response.text
        same = await client.post("/api/settings", json={"local_llm_base_url": original})
        assert same.status_code == 200


@pytest.mark.parametrize("stage", range(4))
async def test_clean_install_runs_without_services(monkeypatch, tmp_path, stage):
    from app.config import load_settings

    def reject_network(*args, **kwargs):
        pytest.fail("Demo attempted a direct network request")

    monkeypatch.setattr(pipeline_module, "_direct_http_client", reject_network)
    for key in ("LOCAL_LLM_BASE_URL", "LOCAL_LLM_API_KEY", "OXYLABS_WEB_API_KEY", "DEMO_MODE"):
        monkeypatch.delenv(key, raising=False)
    settings = load_settings(tmp_path / ".env")
    assert settings.demo_mode and not settings.secrets()
    bundle = build_client(settings=settings)
    async with bundle.client as client:
        events, _ = await consume_sse(client, f"/api/diff/stream?query=best+hatchback&stage={stage}")
        assert events_of(events, EV_RUN_COMPLETE)
        assert events_of(events, EV_SYNTHESIS_COMPLETE)[0]["data"]["mock"] is True
        assert not bundle.llm.requests and not bundle.oxylabs.requests


async def test_local_text_model_with_sample_data():
    from app.config import Settings

    bundle = build_client(settings=Settings())
    async with bundle.client as client:
        update = await client.post("/api/settings", json={
            "local_llm_base_url": "http://127.0.0.1:11434/v1",
            "local_llm_model": "local-preview",
        })
        assert update.status_code == 200
        events, _ = await consume_sse(
            client, "/api/diff/stream?query=best+hatchback&stage=1&demo_mode=true&mock_llm=false"
        )
        result = events_of(events, EV_SYNTHESIS_COMPLETE)[0]["data"]
        assert result["mock"] is False
        assert result["model"] == "local-preview"
        assert not bundle.oxylabs.requests
        assert len(bundle.llm.requests) == 1
        request = bundle.llm.requests[0]
        assert request.url.path == "/v1/chat/completions"
        assert "authorization" not in request.headers
        assert b"best hatchback" in request.content.lower()
        assert b"image_url" not in request.content
