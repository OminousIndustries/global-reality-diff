"""Tests for cross-region URL diversity selection, multi-candidate fallback,
PARTIAL graceful degradation, and full Stage 2/3 error telemetry."""

from __future__ import annotations

import base64
import io
import json

import httpx
from PIL import Image

from app.events import (
    EV_INSPECTOR_EVENT,
    EV_REGION_STATUS,
    EV_SCREENSHOT_READY,
    EV_SYNTHESIS_COMPLETE,
)
from app.oxylabs_client import OxylabsClient, SearchResponse, SearchResult
from app.selector import (
    build_regional_selection_plans,
    clean_scrape_url,
    extract_domain,
    normalize_url,
)
from tests.conftest import (
    DUMMY_OXYLABS_KEY,
    RecordingTransport,
    build_client,
    consume_sse,
    events_of,
    json_response,
    make_router,
)


def _tiny_png_b64() -> str:
    buf = io.BytesIO()
    Image.new("RGB", (320, 200), (20, 40, 80)).save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


# ---------------------------------------------------------------------------
# Unit tests: URL normalization & cross-region diversity selector
# ---------------------------------------------------------------------------
def test_url_normalization_and_domain_extraction():
    assert clean_scrape_url("https://en.wikipedia.org/wiki/AI_bubble#History") == (
        "https://en.wikipedia.org/wiki/AI_bubble"
    )
    assert normalize_url("https://www.Example.com/post/?utm_source=x&id=7#top") == (
        "example.com/post?id=7"
    )
    assert extract_domain("https://en.wikipedia.org/wiki/AI_bubble") == "wikipedia.org"
    assert extract_domain("https://www.drive.com.au/news/") == "drive.com.au"
    assert extract_domain("https://www.bbc.co.uk/news/tech") == "bbc.co.uk"


def test_selector_avoids_wikipedia_and_deduplicates_across_five_regions():
    """When all 5 countries rank the same Wikipedia page #1, every country picks
    a distinct non-Wikipedia local/regional publication instead."""
    wiki = SearchResult(
        title="AI bubble - Wikipedia",
        url="https://en.wikipedia.org/wiki/AI_bubble#History",
        position=1,
        snippet="Wikipedia overview.",
    )
    shared_global = SearchResult(
        title="Global AI hype piece",
        url="https://www.reuters.com/tech/ai-bubble-global/",
        position=2,
        snippet="Global wire.",
    )
    search_by_country = {
        "US": SearchResponse("Is AI in a bubble?", "US", [
            wiki, shared_global,
            SearchResult("WSJ AI spending", "https://www.wsj.com/tech/ai-spending", 3),
        ]),
        "DE": SearchResponse("Is AI in a bubble?", "DE", [
            wiki, shared_global,
            SearchResult("Heise KI-Blase", "https://www.heise.de/news/ki-blase", 3),
        ]),
        "JP": SearchResponse("Is AI in a bubble?", "JP", [
            wiki, shared_global,
            SearchResult("Nikkei AI", "https://www.nikkei.com/article/ai-bubble", 3),
        ]),
        "AU": SearchResponse("Is AI in a bubble?", "AU", [
            wiki, shared_global,
            SearchResult("ABC AU AI", "https://www.abc.net.au/news/ai-bubble", 3),
        ]),
        "IN": SearchResponse("Is AI in a bubble?", "IN", [
            wiki, shared_global,
            SearchResult("Livemint India AI", "https://www.livemint.com/technology/india-ai-bubble", 3),
        ]),
    }
    countries = ["US", "DE", "JP", "AU", "IN"]
    plans = build_regional_selection_plans(search_by_country, countries, primary_slots=1)

    primaries = {cc: plans[cc].candidates[0].url for cc in countries}
    assert all("wikipedia.org" not in u for u in primaries.values())
    assert len(set(primaries.values())) == 5, f"expected 5 distinct URLs, got {primaries}"
    assert primaries["DE"] == "https://www.heise.de/news/ki-blase"
    assert primaries["AU"] == "https://www.abc.net.au/news/ai-bubble"
    assert primaries["IN"] == "https://www.livemint.com/technology/india-ai-bubble"
    assert plans["IN"].skipped_top_reason == "avoided_global_reference_wikipedia"


def test_selector_skips_unscrapeable_pdf_and_youtube_and_prefers_local_cctld():
    search_by_country = {
        "IN": SearchResponse("best hatchback", "IN", [
            SearchResult("YouTube Review", "https://www.youtube.com/watch?v=abc123", 1),
            SearchResult("Brochure PDF", "https://example.com/hatchback-2026.pdf", 2),
            SearchResult("AU Review", "https://www.drive.com.au/best-hatchback", 3),
            SearchResult("CarWale India", "https://www.carwale.com/new/best-hatchbacks/", 4),
            SearchResult("Autocar India", "https://www.autocarindia.com/cars/hatchbacks", 5),
        ])
    }
    plans = build_regional_selection_plans(search_by_country, ["IN"], primary_slots=1)
    ordered = [c.url for c in plans["IN"].candidates]
    assert ordered[0] in (
        "https://www.carwale.com/new/best-hatchbacks/",
        "https://www.autocarindia.com/cars/hatchbacks",
    )
    # Unscrapeable URLs still exist only at the very tail as last-resort fallbacks
    assert ordered[-1] in (
        "https://www.youtube.com/watch?v=abc123",
        "https://example.com/hatchback-2026.pdf",
    )
    assert plans["IN"].skipped_top_reason == "skipped_unscrapeable_top_url"


# ---------------------------------------------------------------------------
# End-to-end SSE pipeline tests: fallback, PARTIAL degradation & telemetry
# ---------------------------------------------------------------------------
async def test_stage3_falls_back_to_second_candidate_on_400_and_emits_full_inspector():
    """If candidate #1 for IN returns HTTP 400 VALIDATION_ERROR, Stage 3 logs the
    full 400 payload + RFC 9457 error to Inspector, automatically tries candidate #2,
    and succeeds with 200 OK + screenshot."""
    png_b64 = _tiny_png_b64()
    scraped_urls: list[str] = []

    def oxylabs_router(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        if request.url.path == "/v1/search":
            loc = body.get("location")
            if loc == "IN":
                return json_response({
                    "state": "done",
                    "results": [
                        {"title": "Bad IN Target", "url": "https://bad.in/article-1", "outline": ["a"], "metadata": {"position": 1}},
                        {"title": "Good IN Target", "url": "https://good.in/article-2", "outline": ["b"], "metadata": {"position": 2}},
                    ],
                    "metadata": {"request_id": "req-search-in"},
                })
            return json_response({
                "state": "done",
                "results": [
                    {"title": f"{loc} Article", "url": f"https://news.{loc.lower()}/story", "outline": ["ok"], "metadata": {"position": 1}},
                ],
                "metadata": {"request_id": f"req-search-{loc}"},
            })
        if request.url.path == "/v1/scrape":
            url = body.get("url", "")
            scraped_urls.append(url)
            if "bad.in" in url:
                return httpx.Response(
                    400,
                    json={
                        "status": 400,
                        "title": "VALIDATION_ERROR",
                        "detail": "Target URL rejected by scraper",
                        "errors": [{"pointer": "#/url", "detail": "Unsupported domain"}],
                        "metadata": {"request_id": "req-400-in"},
                    },
                )
            return json_response({
                "state": "done",
                "results": [{
                    "url": url,
                    "screenshot": png_b64,
                    "json": {"headline": "India Hatchbacks 2026", "sentiment": "positive"},
                }],
                "metadata": {"request_id": "req-ok-scrape"},
            })
        return httpx.Response(404)

    bundle = build_client(oxylabs_router=oxylabs_router)
    events, _ = await consume_sse(
        bundle.client,
        "/api/diff/stream?query=best+hatchback&stage=3&countries=US,IN&mock_llm=true",
    )

    assert "https://bad.in/article-1" in scraped_urls
    assert "https://good.in/article-2" in scraped_urls

    # IN must end DONE with a real screenshot from fallback #2
    in_statuses = [
        e["data"] for e in events_of(events, EV_REGION_STATUS) if e["data"]["country"] == "IN"
    ]
    assert in_statuses[-1]["status"] == "DONE"
    assert "Fallback #2" in (in_statuses[-1].get("detail") or "")

    shots = [e["data"] for e in events_of(events, EV_SCREENSHOT_READY) if e["data"]["country"] == "IN"]
    assert len(shots) == 1
    assert shots[0]["url"] == "https://good.in/article-2"

    # Full Stage 3 request payload + RFC 9457 error must be in the 400 inspector event
    err_insp = [
        e["data"] for e in events_of(events, EV_INSPECTOR_EVENT)
        if e["data"].get("endpoint") == "/v1/scrape" and e["data"].get("http_status") == 400
    ]
    assert len(err_insp) == 1
    assert err_insp[0]["request"]["run_js"] is True
    assert err_insp[0]["request"]["output"] == ["screenshot", "json"]
    assert err_insp[0]["error"]["title"] == "VALIDATION_ERROR"
    assert err_insp[0]["fallback_next"] is True
    await bundle.client.aclose()


async def test_stage3_degrades_to_partial_when_all_scrapes_fail_and_aligns_vision_order():
    """If ALL scrape candidates for IN fail with 400, IN degrades to PARTIAL
    (not dropped), contributes its search snippets to synthesis, and Qwen4 Vision
    receives exact image_countries=['US'] matching the 1 attached image."""
    png_b64 = _tiny_png_b64()
    captured_llm_payloads: list[dict] = []

    def oxylabs_router(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        if request.url.path == "/v1/search":
            loc = body.get("location")
            return json_response({
                "state": "done",
                "results": [
                    {"title": f"{loc} Story 1", "url": f"https://site1.{loc.lower()}/a", "outline": ["local snippet"], "metadata": {"position": 1}},
                    {"title": f"{loc} Story 2", "url": f"https://site2.{loc.lower()}/b", "outline": ["second snippet"], "metadata": {"position": 2}},
                ],
                "metadata": {"request_id": f"req-s-{loc}"},
            })
        if request.url.path == "/v1/scrape":
            if body.get("location") == "IN":
                return httpx.Response(
                    400,
                    json={"status": 400, "title": "VALIDATION_ERROR", "detail": "blocked url"},
                )
            return json_response({
                "state": "done",
                "results": [{"url": body["url"], "screenshot": png_b64, "json": {"headline": "US Story"}}],
                "metadata": {"request_id": "req-us-ok"},
            })
        return httpx.Response(404)

    def llm_router(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        captured_llm_payloads.append(body)
        return json_response({
            "model": "qwen4-35b-a3b",
            "choices": [{
                "finish_reason": "stop",
                "message": {
                    "content": json.dumps({
                        "divergence_score": 55,
                        "divergence_band": "regional_shift",
                        "executive_summary": "US and IN diverge; IN synthesized from snippets.",
                        "global_consensus": [],
                        "regional_blind_spots": [],
                        "per_region": [
                            {"country_code": "US", "country_name": "United States", "sentiment": "mixed", "headline_framing": "US"},
                            {"country_code": "IN", "country_name": "India", "sentiment": "mixed", "headline_framing": "IN snippets"},
                        ],
                        "visual_comparison": {"overall": "1 shot attached", "per_region": [{"country_code": "US", "layout": "grid"}]},
                    }),
                },
            }],
        })

    bundle = build_client(oxylabs_router=oxylabs_router, llm_router=llm_router)
    events, _ = await consume_sse(
        bundle.client,
        "/api/diff/stream?query=test&stage=3&countries=US,IN&mock_llm=false",
    )

    in_statuses = [
        e["data"] for e in events_of(events, EV_REGION_STATUS) if e["data"]["country"] == "IN"
    ]
    assert in_statuses[-1]["status"] == "PARTIAL"
    assert in_statuses[-1]["http_status"] == 400

    # Verify LLM prompt received IN's search results + degraded note, AND exact image order "US" (not "US, IN")
    assert len(captured_llm_payloads) == 1
    user_content = captured_llm_payloads[0]["messages"][1]["content"]
    assert isinstance(user_content, list)
    image_parts = [p for p in user_content if p.get("type") == "image_url"]
    text_part = next(p["text"] for p in user_content if p.get("type") == "text")
    assert len(image_parts) == 1
    assert "exact country order: US." in text_part
    assert "### India (IN)" in text_part
    assert "full page/visual scrape unavailable" in text_part
    assert events_of(events, EV_SYNTHESIS_COMPLETE)
    await bundle.client.aclose()


async def test_stage2_and_stage3_search_400_emits_inspector_event():
    def oxylabs_router(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/search":
            return httpx.Response(
                400,
                json={
                    "status": 400,
                    "title": "VALIDATION_ERROR",
                    "detail": "Invalid location",
                    "errors": [{"pointer": "#/location", "detail": "Unsupported"}],
                    "metadata": {"request_id": "req-search-400"},
                },
            )
        return httpx.Response(404)

    for stage in (2, 3):
        bundle = build_client(oxylabs_router=oxylabs_router)
        events, _ = await consume_sse(
            bundle.client,
            f"/api/diff/stream?query=test&stage={stage}&countries=IN&mock_llm=true",
        )
        search_errs = [
            e["data"] for e in events_of(events, EV_INSPECTOR_EVENT)
            if e["data"].get("endpoint") == "/v1/search" and e["data"].get("http_status") == 400
        ]
        assert len(search_errs) == 1, f"Stage {stage} missing /v1/search 400 inspector event"
        assert search_errs[0]["error"]["title"] == "VALIDATION_ERROR"
        assert search_errs[0]["request_id"] == "req-search-400"
        await bundle.client.aclose()


async def test_check_connection_does_not_increment_billable_call_counter():
    transport = RecordingTransport(make_router({"/v1/scrapers": lambda req: json_response({"scrapers": []})}))
    client = OxylabsClient(DUMMY_OXYLABS_KEY, transport=transport)
    res = await client.check_connection()
    assert res["status"] == "ok"
    assert client.counter.real_calls == 0
    await client.aclose()
