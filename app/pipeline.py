"""Four-stage pipeline orchestrator with real-time SSE event emission.

Stages
------
0. Baseline — single local/unlocalized vantage point (DuckDuckGo HTML +
   direct fetches, no Oxylabs, no JS). Highlights the blind-spot gap.
1. Geo-Search — parallel Oxylabs ``/v1/search`` per country; Qwen4
   synthesizes strictly from titles + snippets.
2. Deep Markdown — search + parallel ``/v1/scrape`` (markdown) per country,
   plus best-effort direct raw-HTML size probes (no extra Oxylabs credits).
3. Visual Proof & Vision — ``/v1/scrape`` with ``run_js: true`` + screenshot
   + AI parsing; full-res PNGs stored for the browser, downscaled JPEGs sent
   to Qwen4 Vision.

All regional work runs through ``asyncio.gather(..., return_exceptions=True)``
so a single slow/failed country never aborts the run.
"""

from __future__ import annotations

import asyncio
import html as html_module
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Optional
from urllib.parse import parse_qs, urlparse

import httpx

from . import events as ev
from .config import Settings, sanitize_payload
from .countries import country_name
from .demo import (
    DemoOxylabsProvider,
    build_demo_baseline,
    build_mock_synthesis,
)
from .llm_client import LLMClient, LLMError
from .models import RealityDiff
from .oxylabs_client import (
    AI_PARSE_PROMPT,
    ApiCounter,
    OxylabsClient,
    OxylabsError,
    ScrapeResponse,
    SearchResponse,
)
from .parser import parse_synthesis
from .prompts import build_stage_messages
from .runs import RunRecord, RunStore
from .selector import CountrySelectionPlan, build_regional_selection_plans
from .vision import downscale_for_vision, sniff_image_format

logger = logging.getLogger("grd.pipeline")

SEARCH_MAX_RESULTS = 8
STAGE2_TARGET_DOCS = 2
STAGE2_MAX_ATTEMPTS = 4
STAGE3_MAX_ATTEMPTS = 3

STAGE_NAMES = {
    0: "Baseline (Local Free Fetch)",
    1: "Geo-Search",
    2: "Deep Markdown",
    3: "Visual Proof & Vision",
}

BASELINE_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
DDG_HTML_URL = "https://html.duckduckgo.com/html/"


@dataclass
class AppContext:
    """Shared runtime context injected into the FastAPI app."""

    settings: Settings
    counter: ApiCounter
    runs: RunStore
    oxylabs_transport: Optional[httpx.AsyncBaseTransport] = None
    llm_transport: Optional[httpx.AsyncBaseTransport] = None


@dataclass
class RegionOutcome:
    country: str
    ok: bool
    data: Any = None
    error: Optional[BaseException] = None
    latency_ms: int = 0
    http_status: Optional[int] = None
    detail: Optional[str] = None


# ---------------------------------------------------------------------------
# Stage 0 helpers: local baseline search + direct fetch probes
# ---------------------------------------------------------------------------
def _direct_http_client(timeout: float) -> httpx.AsyncClient:
    """Direct (non-Oxylabs) HTTP client for baseline/probe traffic."""
    return httpx.AsyncClient(
        timeout=timeout, follow_redirects=True, headers={"User-Agent": BASELINE_UA}
    )


def _decode_ddg_href(href: str) -> str:
    href = html_module.unescape(href or "")
    if href.startswith("//"):
        href = f"https:{href}"
    try:
        parsed = urlparse(href)
    except ValueError:
        return href
    if "duckduckgo.com" in (parsed.netloc or "") and parsed.path.startswith("/l/"):
        query = parse_qs(parsed.query)
        if query.get("uddg"):
            return query["uddg"][0]
    return href


def _strip_tags(fragment: str) -> str:
    text = re.sub(r"<[^>]+>", " ", fragment or "")
    text = html_module.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def parse_ddg_html(html_text: str) -> list[dict[str, str]]:
    """Parse DuckDuckGo HTML-endpoint results defensively (regex, no deps)."""
    link_re = re.compile(
        r'class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>', re.DOTALL | re.IGNORECASE
    )
    snippet_re = re.compile(
        r'class="result__snippet"[^>]*>(.*?)</(?:a|div)>', re.DOTALL | re.IGNORECASE
    )
    links = link_re.findall(html_text)
    snippets = [m[0] if isinstance(m, tuple) else m for m in snippet_re.findall(html_text)]
    results: list[dict[str, str]] = []
    for index, (href, title_html) in enumerate(links):
        url = _decode_ddg_href(href)
        if not url.startswith("http"):
            continue
        results.append(
            {
                "title": _strip_tags(title_html)[:200],
                "url": url,
                "snippet": _strip_tags(snippets[index])[:400] if index < len(snippets) else "",
            }
        )
    return results


async def duckduckgo_html_search(query: str, *, timeout: float = 10.0) -> dict[str, Any]:
    """Best-effort local (unlocalized, no-proxy, no-JS) search."""
    try:
        async with _direct_http_client(timeout) as client:
            response = await client.post(DDG_HTML_URL, data={"q": query})
        body = response.text or ""
        lowered = body.lower()
        return {
            "status": response.status_code,
            "results": parse_ddg_html(body),
            "captcha": ("captcha" in lowered) or ("anomaly" in lowered and "modal" in lowered),
            "bytes": len(body.encode("utf-8", errors="replace")),
        }
    except (httpx.TimeoutException, httpx.TransportError) as exc:
        return {"status": None, "results": [], "captcha": False, "bytes": 0, "error": type(exc).__name__}
    except Exception as exc:  # pragma: no cover - defensive
        return {"status": None, "results": [], "captcha": False, "bytes": 0, "error": type(exc).__name__}


async def direct_fetch_probe(url: str, *, timeout: float = 8.0) -> dict[str, Any]:
    """Direct fetch of one URL: real status code, bot-block / JS-shell flags."""
    try:
        async with _direct_http_client(timeout) as client:
            response = await client.get(url)
        body = response.text or ""
        head = body[:4000].lower()
        blocked = (
            response.status_code in (401, 403, 429)
            or "captcha" in head
            or "are you a robot" in head
        )
        js_shell = (
            len(body) < 3000
            and body.count("<script") >= 3
            and "<noscript" not in head
        )
        return {
            "url": url,
            "status": response.status_code,
            "bytes": len(response.content),
            "blocked": blocked,
            "js_shell": js_shell,
            "error": None,
        }
    except httpx.TimeoutException:
        return {"url": url, "status": None, "bytes": 0, "blocked": True, "js_shell": False, "error": "timeout"}
    except Exception as exc:
        return {"url": url, "status": None, "bytes": 0, "blocked": False, "js_shell": False, "error": type(exc).__name__}


async def probe_raw_html(url: str, *, timeout: float = 6.0) -> dict[str, Any]:
    """Stage 2 best-effort raw-HTML size probe (direct, non-Oxylabs).

    Never raises and never burns Oxylabs credits; denial is noted gracefully.
    """
    try:
        async with _direct_http_client(timeout) as client:
            response = await client.get(url)
        return {
            "url": url,
            "status": response.status_code,
            "html_bytes": len(response.content),
            "blocked": response.status_code in (401, 403, 429),
            "error": None,
        }
    except httpx.TimeoutException:
        return {"url": url, "status": None, "html_bytes": None, "blocked": None, "error": "timeout"}
    except Exception as exc:
        return {"url": url, "status": None, "html_bytes": None, "blocked": None, "error": type(exc).__name__}


# ---------------------------------------------------------------------------
# Event payload builders
# ---------------------------------------------------------------------------
def _region_status(
    run: RunRecord,
    country: str,
    status: str,
    *,
    phase: Optional[str] = None,
    latency_ms: Optional[int] = None,
    http_status: Optional[int] = None,
    detail: Optional[str] = None,
    result_count: Optional[int] = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "run_id": run.run_id,
        "country": country,
        "country_name": (
            "Local (unlocalized vantage point)" if country == "LOCAL" else country_name(country)
        ),
        "status": status,
    }
    if phase:
        payload["phase"] = phase
    if latency_ms is not None:
        payload["latency_ms"] = latency_ms
    if http_status is not None:
        payload["http_status"] = http_status
    if detail:
        payload["detail"] = str(detail)[:300]
    if result_count is not None:
        payload["result_count"] = result_count
    return payload


def _inspector_oxylabs(
    run: RunRecord,
    stage: int,
    endpoint: str,
    response: Any,
    demo_mode: bool,
    **extra: Any,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "kind": "oxylabs",
        "run_id": run.run_id,
        "stage": stage,
        "endpoint": endpoint,
        "request": getattr(response, "request_payload", {}),
        "http_status": getattr(response, "http_status", None),
        "request_id": getattr(response, "request_id", None),
        "latency_ms": getattr(response, "latency_ms", None),
        "cached": getattr(response, "cached", False),
        "demo": demo_mode or getattr(response, "demo", False),
    }
    payload.update(extra)
    return payload


def _redact(text: str, settings: Settings) -> str:
    for secret in settings.secrets():
        if secret and secret in text:
            text = text.replace(secret, "[REDACTED]")
    return text


def _log_oxylabs_error(
    run: RunRecord, cc: str, endpoint: str, exc: OxylabsError, settings: Settings
) -> None:
    msg = _redact(str(exc), settings)
    logger.warning(
        "run=%s country=%s endpoint=%s status=%s request_id=%s detail=%s",
        run.run_id,
        cc,
        endpoint,
        exc.status,
        exc.request_id,
        msg[:300],
    )


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------
class PipelineRunner:
    def __init__(self, ctx: AppContext) -> None:
        self.ctx = ctx

    # -- entry point ---------------------------------------------------------
    async def run(
        self,
        *,
        run_id: str,
        query: str,
        stage: int,
        countries: list[str],
        demo_mode: bool,
        mock_llm: bool,
        queue: "asyncio.Queue[Any]",
    ) -> None:
        settings = self.ctx.settings
        run = self.ctx.runs.create(
            run_id, query=query, stage=stage, countries=countries, demo_mode=demo_mode
        )
        started = time.monotonic()

        async def emit(event: str, data: dict[str, Any]) -> None:
            await queue.put({"event": event, "data": data})

        async def emit_counter() -> None:
            snapshot = self.ctx.counter.snapshot()
            await emit(ev.EV_API_COUNTER, {**snapshot, "demo_mode": demo_mode})

        provider: Any = None
        llm: Optional[LLMClient] = None
        try:
            await emit(
                ev.EV_RUN_STARTED,
                {
                    "run_id": run_id,
                    "query": query,
                    "stage": stage,
                    "stage_name": STAGE_NAMES.get(stage, f"Stage {stage}"),
                    "countries": countries,
                    "country_names": {cc: country_name(cc) for cc in countries},
                    "demo_mode": demo_mode,
                    "mock_llm": bool(mock_llm),
                    "model": settings.local_llm_model,
                    "reasoning_effort": settings.local_llm_reasoning_effort,
                    "started_at": started,
                },
            )
            if demo_mode:
                provider = DemoOxylabsProvider(self.ctx.counter, query=query)
            else:
                provider = OxylabsClient(
                    settings.oxylabs_web_api_key,
                    transport=self.ctx.oxylabs_transport,
                    counter=self.ctx.counter,
                )
            if not mock_llm:
                llm = LLMClient(
                    settings.local_llm_base_url,
                    settings.local_llm_api_key,
                    model=settings.local_llm_model,
                    transport=self.ctx.llm_transport,
                )
            await emit_counter()

            common: dict[str, Any] = dict(
                run=run,
                query=query,
                countries=countries,
                provider=provider,
                emit=emit,
                emit_counter=emit_counter,
                llm=llm,
                mock_llm=bool(mock_llm),
                demo_mode=demo_mode,
            )
            if stage == 0:
                await self._stage_baseline(**common)
            elif stage == 1:
                await self._stage_geo_search(**common)
            elif stage == 2:
                await self._stage_deep_markdown(**common)
            else:
                await self._stage_visual(**common)

            run.status = "complete"
            await emit(
                ev.EV_RUN_COMPLETE,
                {
                    "run_id": run_id,
                    "stage": stage,
                    "duration_ms": int((time.monotonic() - started) * 1000),
                    "oxylabs_real_calls": self.ctx.counter.real_calls,
                    "oxylabs_simulated_calls": self.ctx.counter.simulated_calls,
                    "demo_mode": demo_mode,
                },
            )
        except asyncio.CancelledError:
            run.status = "cancelled"
            raise
        except Exception as exc:
            detail = _redact(str(exc) or type(exc).__name__, settings)
            logger.exception("run %s failed", run_id)
            run.status = "error"
            run.error = detail
            await emit(
                ev.EV_RUN_ERROR,
                {
                    "run_id": run_id,
                    "stage": stage,
                    "error": type(exc).__name__,
                    "detail": detail[:500],
                },
            )
        finally:
            if provider is not None and hasattr(provider, "aclose"):
                await provider.aclose()  # type: ignore[attr-defined]
            if llm is not None:
                await llm.aclose()
            await queue.put(ev.STREAM_END)

    # -- Stage 1: Geo-Search ---------------------------------------------------
    async def _stage_geo_search(
        self, *, run: RunRecord, query: str, countries: list[str], provider: Any,
        emit, emit_counter, llm: Optional[LLMClient], mock_llm: bool, demo_mode: bool,
    ) -> None:
        for cc in countries:
            await emit(ev.EV_REGION_STATUS, _region_status(run, cc, "QUEUED", phase="search"))

        async def one(cc: str) -> RegionOutcome:
            await emit(ev.EV_REGION_STATUS, _region_status(run, cc, "SEARCHING", phase="search"))
            started = time.monotonic()
            try:
                response: SearchResponse = await provider.search(
                    query, location=cc, max_results=SEARCH_MAX_RESULTS
                )
                latency = int((time.monotonic() - started) * 1000)
                await emit(
                    ev.EV_REGION_STATUS,
                    _region_status(
                        run, cc, "DONE", phase="search", latency_ms=latency,
                        http_status=response.http_status, result_count=len(response.results),
                    ),
                )
                await emit(
                    ev.EV_INSPECTOR_EVENT,
                    _inspector_oxylabs(run, 1, "/v1/search", response, demo_mode,
                                       result_count=len(response.results)),
                )
                await emit_counter()
                return RegionOutcome(cc, True, data=response, latency_ms=latency,
                                     http_status=response.http_status)
            except OxylabsError as exc:
                latency = int((time.monotonic() - started) * 1000)
                _log_oxylabs_error(run, cc, "/v1/search", exc, self.ctx.settings)
                status = "BLOCKED" if exc.status in (401, 403) else "ERROR"
                await emit(
                    ev.EV_REGION_STATUS,
                    _region_status(run, cc, status, phase="search", latency_ms=latency,
                                   http_status=exc.status, detail=_redact(str(exc), self.ctx.settings)),
                )
                await emit(
                    ev.EV_INSPECTOR_EVENT,
                    {
                        "kind": "oxylabs", "run_id": run.run_id, "stage": 1,
                        "endpoint": "/v1/search",
                        "request": sanitize_payload(
                            {"query": query, "max_results": SEARCH_MAX_RESULTS, "location": cc}
                        ),
                        "http_status": exc.status, "request_id": exc.request_id,
                        "latency_ms": latency, "error": exc.to_dict(), "demo": demo_mode,
                    },
                )
                await emit_counter()
                return RegionOutcome(cc, False, error=exc, latency_ms=latency,
                                     http_status=exc.status, detail=str(exc))
            except Exception as exc:  # absolute isolation inside the task
                latency = int((time.monotonic() - started) * 1000)
                await emit(
                    ev.EV_REGION_STATUS,
                    _region_status(run, cc, "ERROR", phase="search", latency_ms=latency,
                                   detail=_redact(str(exc), self.ctx.settings)),
                )
                return RegionOutcome(cc, False, error=exc, latency_ms=latency)

        outcomes = await asyncio.gather(
            *(one(cc) for cc in countries), return_exceptions=True
        )
        regions: list[dict[str, Any]] = []
        failed: list[str] = []
        for cc, outcome in zip(countries, outcomes):
            if isinstance(outcome, BaseException):
                outcome = RegionOutcome(cc, False, error=outcome, detail=str(outcome))
            if outcome.ok and isinstance(outcome.data, SearchResponse):
                regions.append(
                    {
                        "code": cc,
                        "name": country_name(cc),
                        "results": [
                            {"title": r.title, "url": r.url, "snippet": r.snippet,
                             "position": r.position}
                            for r in outcome.data.results
                        ],
                        "request_id": outcome.data.request_id,
                    }
                )
            else:
                failed.append(cc)
        await self._synthesize(
            stage=1, query=query, regions=regions, failed_regions=failed,
            llm=llm, mock_llm=mock_llm, expected_countries=countries, run=run,
            emit=emit, demo_mode=demo_mode,
        )

    # -- Shared Phase A helper for Stages 2 & 3 --------------------------------
    async def _parallel_search_phase(
        self,
        *,
        run: RunRecord,
        stage: int,
        phase_name: str,
        query: str,
        countries: list[str],
        provider: Any,
        emit,
        emit_counter,
        demo_mode: bool,
    ) -> tuple[dict[str, SearchResponse], dict[str, float], list[str]]:
        """Run ``/v1/search`` concurrently for every country before target selection."""
        for cc in countries:
            await emit(ev.EV_REGION_STATUS, _region_status(run, cc, "QUEUED", phase=phase_name))

        started_by_country: dict[str, float] = {}

        async def search_one(cc: str) -> RegionOutcome:
            started = time.monotonic()
            started_by_country[cc] = started
            await emit(ev.EV_REGION_STATUS, _region_status(run, cc, "SEARCHING", phase=phase_name))
            try:
                resp: SearchResponse = await provider.search(
                    query, location=cc, max_results=SEARCH_MAX_RESULTS
                )
                await emit(
                    ev.EV_INSPECTOR_EVENT,
                    _inspector_oxylabs(
                        run, stage, "/v1/search", resp, demo_mode,
                        result_count=len(resp.results),
                    ),
                )
                await emit_counter()
                return RegionOutcome(
                    cc, True, data=resp,
                    latency_ms=int((time.monotonic() - started) * 1000),
                    http_status=resp.http_status,
                )
            except OxylabsError as exc:
                latency = int((time.monotonic() - started) * 1000)
                _log_oxylabs_error(run, cc, "/v1/search", exc, self.ctx.settings)
                status = "BLOCKED" if exc.status in (401, 403) else "ERROR"
                await emit(
                    ev.EV_REGION_STATUS,
                    _region_status(
                        run, cc, status, phase=phase_name, latency_ms=latency,
                        http_status=exc.status, detail=_redact(str(exc), self.ctx.settings),
                    ),
                )
                await emit(
                    ev.EV_INSPECTOR_EVENT,
                    {
                        "kind": "oxylabs", "run_id": run.run_id, "stage": stage,
                        "endpoint": "/v1/search",
                        "request": sanitize_payload(
                            {"query": query, "max_results": SEARCH_MAX_RESULTS, "location": cc}
                        ),
                        "http_status": exc.status, "request_id": exc.request_id,
                        "latency_ms": latency, "error": exc.to_dict(), "demo": demo_mode,
                    },
                )
                await emit_counter()
                return RegionOutcome(
                    cc, False, error=exc, latency_ms=latency,
                    http_status=exc.status, detail=str(exc),
                )
            except Exception as exc:
                latency = int((time.monotonic() - started) * 1000)
                await emit(
                    ev.EV_REGION_STATUS,
                    _region_status(
                        run, cc, "ERROR", phase=phase_name, latency_ms=latency,
                        detail=_redact(str(exc), self.ctx.settings),
                    ),
                )
                return RegionOutcome(cc, False, error=exc, latency_ms=latency, detail=str(exc))

        outcomes = await asyncio.gather(
            *(search_one(cc) for cc in countries), return_exceptions=True
        )
        search_by_country: dict[str, SearchResponse] = {}
        failed_search: list[str] = []
        for cc, outcome in zip(countries, outcomes):
            if isinstance(outcome, BaseException):
                failed_search.append(cc)
                continue
            if outcome.ok and isinstance(outcome.data, SearchResponse):
                search_by_country[cc] = outcome.data
            else:
                failed_search.append(cc)
        return search_by_country, started_by_country, failed_search

    # -- Stage 2: Deep Markdown ------------------------------------------------
    async def _stage_deep_markdown(
        self, *, run: RunRecord, query: str, countries: list[str], provider: Any,
        emit, emit_counter, llm: Optional[LLMClient], mock_llm: bool, demo_mode: bool,
    ) -> None:
        search_by_country, started_by_country, failed_search = await self._parallel_search_phase(
            run=run, stage=2, phase_name="search+markdown", query=query,
            countries=countries, provider=provider, emit=emit,
            emit_counter=emit_counter, demo_mode=demo_mode,
        )
        plans = build_regional_selection_plans(
            search_by_country, countries, primary_slots=STAGE2_TARGET_DOCS
        )

        async def scrape_region(cc: str) -> RegionOutcome:
            search = search_by_country[cc]
            plan: CountrySelectionPlan = plans.get(cc, CountrySelectionPlan(country=cc))
            started = started_by_country.get(cc, time.monotonic())
            candidates = plan.candidates[:STAGE2_MAX_ATTEMPTS]
            documents: list[dict[str, Any]] = []
            last_error_status: Optional[int] = None
            last_error_detail: Optional[str] = None
            attempts_made = 0

            for idx, pick in enumerate(candidates, start=1):
                if len(documents) >= STAGE2_TARGET_DOCS:
                    break
                attempts_made += 1
                detail_msg = (
                    f"Fallback #{attempts_made}: {pick.domain}" if attempts_made > STAGE2_TARGET_DOCS else pick.url
                )
                await emit(
                    ev.EV_REGION_STATUS,
                    _region_status(run, cc, "SCRAPING_MD", phase="search+markdown", detail=detail_msg),
                )
                try:
                    scraped: ScrapeResponse = await provider.scrape_markdown(pick.url, location=cc)
                except OxylabsError as exc:
                    _log_oxylabs_error(run, cc, "/v1/scrape", exc, self.ctx.settings)
                    last_error_status = exc.status
                    last_error_detail = _redact(str(exc), self.ctx.settings)
                    await emit(
                        ev.EV_INSPECTOR_EVENT,
                        {
                            "kind": "oxylabs", "run_id": run.run_id, "stage": 2,
                            "endpoint": "/v1/scrape",
                            "request": sanitize_payload({"url": pick.url, "location": cc, "output": ["markdown"]}),
                            "http_status": exc.status, "request_id": exc.request_id,
                            "error": exc.to_dict(), "demo": demo_mode,
                            "candidate_rank": idx,
                            "fallback_next": idx < len(candidates),
                        },
                    )
                    await emit_counter()
                    continue
                markdown_bytes = len(scraped.markdown.encode("utf-8"))
                await emit(
                    ev.EV_INSPECTOR_EVENT,
                    _inspector_oxylabs(
                        run, 2, "/v1/scrape", scraped, demo_mode,
                        markdown_bytes=markdown_bytes, final_url=scraped.url,
                        **plan.to_inspector_meta(pick, idx),
                    ),
                )
                await emit_counter()
                documents.append(
                    {
                        "url": scraped.url,
                        "title": pick.title,
                        "markdown": scraped.markdown,
                        "markdown_bytes": markdown_bytes,
                        "scrape": scraped,
                    }
                )

            probe_target = documents[0]["url"] if documents else (candidates[0].url if candidates else None)
            # Keep the demo entirely local, including the HTML size comparison.
            probe = None
            if probe_target and demo_mode and documents:
                sample = "<html><body>" + "".join(
                    f"<p>{html_module.escape(line)}</p>"
                    for line in documents[0]["markdown"].splitlines()
                ) + "</body></html>"
                probe = {"url": probe_target, "status": 200, "blocked": False,
                         "html_bytes": len(sample.encode("utf-8")), "error": None}
            elif probe_target and not demo_mode:
                probe = await probe_raw_html(probe_target)
            if probe:
                note = (
                    "direct access blocked" if probe.get("blocked")
                    else ("direct probe failed" if probe.get("error") else "direct probe ok")
                )
                await emit(
                    ev.EV_INSPECTOR_EVENT,
                    {
                        "kind": "raw_html_probe", "run_id": run.run_id, "stage": 2,
                        "endpoint": "local fixture" if demo_mode else "direct-http (no Oxylabs)",
                        **probe, "note": "simulated HTML" if demo_mode else note,
                        "demo": demo_mode,
                    },
                )
            for document in documents:
                if probe and probe.get("html_bytes"):
                    document["html_bytes"] = probe["html_bytes"]
                    document["reduction_pct"] = round(
                        (1 - document["markdown_bytes"] / probe["html_bytes"]) * 100, 1
                    )
            stats = [
                {
                    "url": d["url"], "markdown_bytes": d["markdown_bytes"],
                    "html_bytes": d.get("html_bytes"), "reduction_pct": d.get("reduction_pct"),
                }
                for d in documents
            ]
            await emit(
                ev.EV_INSPECTOR_EVENT,
                {
                    "kind": "markdown_stats", "run_id": run.run_id, "stage": 2, "country": cc,
                    "documents": stats, "demo": demo_mode,
                },
            )

            latency_ms = int((time.monotonic() - started) * 1000)
            degraded = bool(candidates) and not documents
            if degraded:
                detail = (
                    f"Search OK ({len(search.results)} results); markdown scrape failed on "
                    f"{attempts_made} URL(s) — synthesized from search snippets"
                )
                await emit(
                    ev.EV_REGION_STATUS,
                    _region_status(
                        run, cc, "PARTIAL", phase="search+markdown",
                        latency_ms=latency_ms, http_status=last_error_status,
                        result_count=len(search.results), detail=detail,
                    ),
                )
            else:
                await emit(
                    ev.EV_REGION_STATUS,
                    _region_status(
                        run, cc, "DONE", phase="search+markdown",
                        latency_ms=latency_ms, http_status=search.http_status,
                        result_count=len(search.results),
                    ),
                )
            return RegionOutcome(
                cc, True,
                data={
                    "search": search,
                    "documents": documents,
                    "probe": probe,
                    "scrape_degraded": degraded,
                    "scrape_error": last_error_detail,
                },
            )

        active = [cc for cc in countries if cc in search_by_country]
        outcomes = await asyncio.gather(
            *(scrape_region(cc) for cc in active), return_exceptions=True
        )
        outcome_map: dict[str, RegionOutcome] = {}
        for cc, outcome in zip(active, outcomes):
            if isinstance(outcome, BaseException):
                outcome_map[cc] = RegionOutcome(cc, False, error=outcome, detail=str(outcome))
            else:
                outcome_map[cc] = outcome

        regions: list[dict[str, Any]] = []
        failed: list[str] = list(failed_search)
        for cc in countries:
            if cc not in outcome_map:
                continue
            outcome = outcome_map[cc]
            if outcome.ok and isinstance(outcome.data, dict):
                search = outcome.data["search"]
                documents = [
                    {
                        "url": d["url"],
                        "title": d["title"],
                        "markdown": d["markdown"],
                        "markdown_bytes": d["markdown_bytes"],
                        "html_bytes": d.get("html_bytes"),
                        "reduction_pct": d.get("reduction_pct"),
                    }
                    for d in outcome.data["documents"]
                ]
                region_entry: dict[str, Any] = {
                    "code": cc,
                    "name": country_name(cc),
                    "results": [
                        {"title": r.title, "url": r.url, "snippet": r.snippet}
                        for r in search.results
                    ],
                    "documents": documents,
                }
                if outcome.data.get("scrape_degraded"):
                    region_entry["scrape_degraded"] = True
                    region_entry["scrape_error"] = outcome.data.get("scrape_error")
                regions.append(region_entry)
            else:
                failed.append(cc)
        await self._synthesize(
            stage=2, query=query, regions=regions, failed_regions=failed,
            llm=llm, mock_llm=mock_llm, expected_countries=countries, run=run,
            emit=emit, demo_mode=demo_mode,
        )

    # -- Stage 3: Visual Proof & Vision -----------------------------------------
    async def _stage_visual(
        self, *, run: RunRecord, query: str, countries: list[str], provider: Any,
        emit, emit_counter, llm: Optional[LLMClient], mock_llm: bool, demo_mode: bool,
    ) -> None:
        search_by_country, started_by_country, failed_search = await self._parallel_search_phase(
            run=run, stage=3, phase_name="visual", query=query,
            countries=countries, provider=provider, emit=emit,
            emit_counter=emit_counter, demo_mode=demo_mode,
        )
        plans = build_regional_selection_plans(
            search_by_country, countries, primary_slots=1
        )

        async def capture_region(cc: str) -> RegionOutcome:
            search = search_by_country[cc]
            plan: CountrySelectionPlan = plans.get(cc, CountrySelectionPlan(country=cc))
            started = started_by_country.get(cc, time.monotonic())
            candidates = plan.candidates[:STAGE3_MAX_ATTEMPTS]

            if not candidates:
                await emit(
                    ev.EV_REGION_STATUS,
                    _region_status(
                        run, cc, "PARTIAL", phase="visual",
                        latency_ms=int((time.monotonic() - started) * 1000),
                        result_count=len(search.results),
                        detail="Search OK but no scrapeable URL returned",
                    ),
                )
                return RegionOutcome(
                    cc, True,
                    data={
                        "search": search, "scrape": None, "vision": None,
                        "scrape_degraded": True, "scrape_error": "no scrapeable URL",
                    },
                )

            chosen_scrape: Optional[ScrapeResponse] = None
            chosen_pick = candidates[0]
            chosen_attempt = 1
            fallback_without_shot: Optional[tuple[ScrapeResponse, Any, int]] = None
            last_error_status: Optional[int] = None
            last_error_detail: Optional[str] = None
            attempts_made = 0

            for idx, pick in enumerate(candidates, start=1):
                attempts_made = idx
                detail_msg = (
                    f"Fallback #{idx}: {pick.domain}" if idx > 1 else pick.url
                )
                await emit(
                    ev.EV_REGION_STATUS,
                    _region_status(run, cc, "CAPTURING_VISUAL", phase="visual", detail=detail_msg),
                )
                try:
                    scraped: ScrapeResponse = await provider.scrape_visual(pick.url, location=cc)
                except OxylabsError as exc:
                    _log_oxylabs_error(run, cc, "/v1/scrape", exc, self.ctx.settings)
                    last_error_status = exc.status
                    last_error_detail = _redact(str(exc), self.ctx.settings)
                    full_req = sanitize_payload(
                        {
                            "url": pick.url,
                            "location": cc,
                            "run_js": True,
                            "device": "desktop",
                            "output": ["screenshot", "json"],
                            "json": {"prompt": AI_PARSE_PROMPT},
                        }
                    )
                    await emit(
                        ev.EV_INSPECTOR_EVENT,
                        {
                            "kind": "oxylabs", "run_id": run.run_id, "stage": 3,
                            "endpoint": "/v1/scrape",
                            "request": full_req,
                            "http_status": exc.status, "request_id": exc.request_id,
                            "latency_ms": exc.attempts and int((time.monotonic() - started) * 1000),
                            "error": exc.to_dict(), "demo": demo_mode,
                            "candidate_rank": idx,
                            "fallback_next": idx < len(candidates),
                        },
                    )
                    await emit_counter()
                    continue

                if scraped.screenshot_bytes:
                    chosen_scrape = scraped
                    chosen_pick = pick
                    chosen_attempt = idx
                    break
                # 2xx succeeded without screenshot bytes: remember as backup, try next URL if available.
                if fallback_without_shot is None:
                    fallback_without_shot = (scraped, pick, idx)
                await emit(
                    ev.EV_INSPECTOR_EVENT,
                    _inspector_oxylabs(
                        run, 3, "/v1/scrape", scraped, demo_mode,
                        final_url=scraped.url,
                        note="2xx returned without screenshot; trying next candidate" if idx < len(candidates) else "2xx returned without screenshot",
                        **plan.to_inspector_meta(pick, idx),
                    ),
                )
                await emit_counter()

            if chosen_scrape is None and fallback_without_shot is not None:
                chosen_scrape, chosen_pick, chosen_attempt = fallback_without_shot

            latency_ms = int((time.monotonic() - started) * 1000)

            if chosen_scrape is None:
                # Graceful degradation: keep search results so this country still enriches synthesis!
                detail = (
                    f"Search OK ({len(search.results)} results); visual scrape failed on "
                    f"{attempts_made} URL(s) ({last_error_status or 'error'}) — synthesized from snippets"
                )
                await emit(
                    ev.EV_REGION_STATUS,
                    _region_status(
                        run, cc, "PARTIAL", phase="visual",
                        latency_ms=latency_ms, http_status=last_error_status,
                        result_count=len(search.results), detail=detail,
                    ),
                )
                return RegionOutcome(
                    cc, True,
                    data={
                        "search": search, "scrape": None, "vision": None,
                        "scrape_degraded": True, "scrape_error": last_error_detail,
                    },
                )

            vision_copy = None
            image_meta: dict[str, Any] = {}
            if chosen_scrape.screenshot_bytes:
                fmt, width, height = sniff_image_format(chosen_scrape.screenshot_bytes)
                content_type = "image/png" if (fmt or "").upper() == "PNG" else "image/png"
                self.ctx.runs.put_screenshot(
                    run.run_id, cc, chosen_scrape.screenshot_bytes,
                    {
                        "url": chosen_scrape.url, "source_url": chosen_pick.url,
                        "content_type": content_type,
                        "width": width, "height": height,
                        "bytes": len(chosen_scrape.screenshot_bytes),
                    },
                )
                vision_copy = downscale_for_vision(chosen_scrape.screenshot_bytes)
                image_meta = {
                    "width": width, "height": height,
                    "bytes": len(chosen_scrape.screenshot_bytes),
                    "content_type": content_type,
                    "vision_width": vision_copy.width,
                    "vision_height": vision_copy.height,
                    "vision_bytes": vision_copy.approx_bytes,
                }
                await emit(
                    ev.EV_SCREENSHOT_READY,
                    {
                        "run_id": run.run_id, "country": cc, "country_name": country_name(cc),
                        "url": chosen_scrape.url, "source_url": chosen_pick.url,
                        "image_url": f"/api/runs/{run.run_id}/screenshots/{cc}",
                        "ai_parsed": chosen_scrape.ai_json, "demo": demo_mode or chosen_scrape.demo,
                        **image_meta,
                    },
                )
            await emit(
                ev.EV_INSPECTOR_EVENT,
                _inspector_oxylabs(
                    run, 3, "/v1/scrape", chosen_scrape, demo_mode,
                    screenshot_bytes=image_meta.get("bytes"),
                    final_url=chosen_scrape.url,
                    ai_parsed_keys=(
                        list(chosen_scrape.ai_json.keys())
                        if isinstance(chosen_scrape.ai_json, dict)
                        else None
                    ),
                    **plan.to_inspector_meta(chosen_pick, chosen_attempt),
                ),
            )
            await emit_counter()
            done_detail = (
                f"Fallback #{chosen_attempt} succeeded ({chosen_pick.domain})"
                if chosen_attempt > 1
                else None
            )
            await emit(
                ev.EV_REGION_STATUS,
                _region_status(
                    run, cc, "DONE", phase="visual",
                    latency_ms=latency_ms,
                    http_status=chosen_scrape.http_status,
                    result_count=len(search.results),
                    detail=done_detail,
                ),
            )
            return RegionOutcome(
                cc, True,
                data={
                    "search": search, "scrape": chosen_scrape, "vision": vision_copy,
                    "scrape_degraded": chosen_scrape.screenshot_bytes is None,
                    "scrape_error": None if chosen_scrape.screenshot_bytes else "no screenshot in response",
                },
            )

        active = [cc for cc in countries if cc in search_by_country]
        outcomes = await asyncio.gather(
            *(capture_region(cc) for cc in active), return_exceptions=True
        )
        outcome_map: dict[str, RegionOutcome] = {}
        for cc, outcome in zip(active, outcomes):
            if isinstance(outcome, BaseException):
                outcome_map[cc] = RegionOutcome(cc, False, error=outcome, detail=str(outcome))
            else:
                outcome_map[cc] = outcome

        regions: list[dict[str, Any]] = []
        failed: list[str] = list(failed_search)
        images: list[str] = []
        image_countries: list[str] = []
        for cc in countries:
            if cc not in outcome_map:
                continue
            outcome = outcome_map[cc]
            if outcome.ok and isinstance(outcome.data, dict):
                search = outcome.data["search"]
                scraped = outcome.data.get("scrape")
                vision = outcome.data.get("vision")
                if vision is not None and len(images) < 6:
                    images.append(vision.data_uri)
                    image_countries.append(cc)
                region_entry: dict[str, Any] = {
                    "code": cc,
                    "name": country_name(cc),
                    "results": [
                        {"title": r.title, "url": r.url, "snippet": r.snippet}
                        for r in search.results
                    ],
                    "ai_parsed": (
                        scraped.ai_json
                        if (scraped is not None and isinstance(scraped.ai_json, dict))
                        else {}
                    ),
                }
                if vision is not None:
                    region_entry["screenshot_url"] = f"/api/runs/{run.run_id}/screenshots/{cc}"
                if outcome.data.get("scrape_degraded"):
                    region_entry["scrape_degraded"] = True
                    region_entry["scrape_error"] = outcome.data.get("scrape_error")
                regions.append(region_entry)
            else:
                failed.append(cc)
        await self._synthesize(
            stage=3, query=query, regions=regions, failed_regions=failed,
            llm=llm, mock_llm=mock_llm, expected_countries=countries, run=run,
            emit=emit, demo_mode=demo_mode, images=images,
            extra={"image_countries": image_countries},
        )

    # -- Stage 0: Baseline --------------------------------------------------------
    async def _stage_baseline(
        self, *, run: RunRecord, query: str, countries: list[str], provider: Any,
        emit, emit_counter, llm: Optional[LLMClient], mock_llm: bool, demo_mode: bool,
    ) -> None:
        await emit(
            ev.EV_REGION_STATUS,
            _region_status(run, "LOCAL", "SEARCHING", phase="baseline",
                           detail="DuckDuckGo HTML endpoint + direct fetches (no proxy, no JS)"),
        )
        if demo_mode:
            baseline = build_demo_baseline(query)
        else:
            baseline = await duckduckgo_html_search(query)
            fetches = []
            for result in baseline.get("results", [])[:3]:
                fetches.append(await direct_fetch_probe(result["url"]))
            baseline["fetches"] = fetches

        blocked = [f for f in baseline.get("fetches", []) if f.get("blocked")]
        shells = [f for f in baseline.get("fetches", []) if f.get("js_shell")]
        await emit(
            ev.EV_INSPECTOR_EVENT,
            {
                "kind": "baseline", "run_id": run.run_id, "stage": 0,
                "endpoint": "duckduckgo-html (local, no Oxylabs)",
                "http_status": baseline.get("status"),
                "result_count": len(baseline.get("results", [])),
                "captcha": bool(baseline.get("captcha")),
                "bytes": baseline.get("bytes"),
                "blocked_fetches": len(blocked),
                "js_shell_fetches": len(shells),
                "demo": demo_mode,
                "note": (
                    "Single local vantage point: non-local regions are unreached; "
                    "bot-blocks and empty JS shells are invisible without geo proxies + JS rendering."
                ),
            },
        )
        statuses = ", ".join(
            str(f.get("status")) for f in baseline.get("fetches", []) if f.get("status") is not None
        )
        await emit(
            ev.EV_REGION_STATUS,
            _region_status(
                run, "LOCAL", "DONE", phase="baseline",
                result_count=len(baseline.get("results", [])),
                detail=(
                    f"Direct fetch statuses: {statuses or 'n/a'}; "
                    f"{len(blocked)} blocked, {len(shells)} empty JS shell(s)"
                ),
            ),
        )
        region = {
            "code": "LOCAL",
            "name": "Local (unlocalized vantage point)",
            "results": baseline.get("results", []),
            "fetches": baseline.get("fetches", []),
        }
        await self._synthesize(
            stage=0, query=query, regions=[region], failed_regions=[],
            llm=llm, mock_llm=mock_llm, expected_countries=[], run=run,
            emit=emit, demo_mode=demo_mode,
            extra={"baseline_note": "This is the ONLY vantage point reached this run."},
        )

    # -- Synthesis ---------------------------------------------------------------
    async def _synthesize(
        self,
        *,
        stage: int,
        query: str,
        regions: list[dict[str, Any]],
        failed_regions: list[str],
        llm: Optional[LLMClient],
        mock_llm: bool,
        expected_countries: list[str],
        run: RunRecord,
        emit,
        demo_mode: bool,
        images: Optional[list[str]] = None,
        extra: Optional[dict[str, Any]] = None,
    ) -> RealityDiff:
        settings = self.ctx.settings
        model = settings.local_llm_model
        effort = settings.local_llm_reasoning_effort
        use_mock = bool(mock_llm) or llm is None
        images = images or []

        await emit(
            ev.EV_SYNTHESIS_STARTED,
            {
                "run_id": run.run_id, "stage": stage,
                "model": "mock-fixture" if use_mock else model,
                "reasoning_effort": None if use_mock else effort,
                "mock": use_mock, "images": len(images),
            },
        )

        reasoning: Optional[str] = None
        extra_warnings: list[str] = []
        meta_model = "mock-fixture"
        latency_ms = 0
        fallback_used = False

        if use_mock:
            diff = build_mock_synthesis(
                stage=stage, query=query, regions=regions,
                failed_regions=failed_regions, extra=extra,
            )
            if mock_llm:
                extra_warnings.append(
                    "mock_llm=true: deterministic fixture-based synthesis (no LLM call)"
                )
        else:
            try:
                messages = build_stage_messages(
                    stage=stage, query=query, regions=regions,
                    failed_regions=failed_regions, images=images, extra=extra,
                )
                result = await llm.chat(messages, reasoning_effort=effort)  # type: ignore[union-attr]
                await emit(
                    ev.EV_INSPECTOR_EVENT,
                    {
                        "kind": "llm", "run_id": run.run_id, "stage": stage,
                        "endpoint": "/chat/completions",
                        "request": {
                            "model": model,
                            "reasoning_effort": effort if result.reasoning_effort_sent else None,
                            "messages": len(messages),
                            "images": len(images),
                            "note": "message bodies omitted for stream size",
                        },
                        "http_status": 200,
                        "latency_ms": result.latency_ms,
                        "response": {
                            "finish_reason": result.finish_reason,
                            "content_chars": len(result.content),
                            "reasoning_chars": len(result.reasoning_content or ""),
                            "retried_without_reasoning": result.retried_without_reasoning,
                        },
                        "demo": False,
                    },
                )
                parsed = parse_synthesis(result.content)
                diff = parsed.reality_diff
                if parsed.repair_applied:
                    extra_warnings.append("model output required light JSON repair")
                reasoning = result.reasoning_content
                meta_model = result.model
                latency_ms = result.latency_ms
                present = {region.country_code for region in diff.per_region}
                missing = [cc for cc in expected_countries if cc not in present]
                if missing:
                    extra_warnings.append(
                        f"per_region coverage missing for: {', '.join(missing)}"
                    )
            except (LLMError, httpx.TransportError, asyncio.TimeoutError) as exc:
                fallback_used = True
                extra_warnings.append(
                    f"local LLM unreachable ({type(exc).__name__}); "
                    "fell back to deterministic mock synthesis"
                )
                logger.warning(
                    "run %s: LLM synthesis failed (%s); using mock fallback",
                    run.run_id, type(exc).__name__,
                )
                diff = build_mock_synthesis(
                    stage=stage, query=query, regions=regions,
                    failed_regions=failed_regions, extra=extra,
                )
                meta_model = "mock-fallback"

        all_warnings = list(diff.warnings)
        for warning in extra_warnings:
            if warning not in all_warnings:
                all_warnings.append(warning)

        await emit(
            ev.EV_SYNTHESIS_COMPLETE,
            {
                "run_id": run.run_id, "stage": stage, "query": query,
                "reality_diff": diff.model_dump(mode="json"),
                "reasoning_content": reasoning,
                "model": meta_model,
                "reasoning_effort": None if (use_mock or fallback_used) else effort,
                "latency_ms": latency_ms,
                "warnings": all_warnings,
                "mock": use_mock or fallback_used,
            },
        )
        return diff
