"""FastAPI application: REST API + SSE streaming + static frontend mount.

Secret hygiene contract:
* ``OXYLABS_WEB_API_KEY`` and ``LOCAL_LLM_API_KEY`` are never returned by any
  endpoint (only ``oxylabs_configured`` / ``local_llm_api_key_configured``
  booleans), never logged (redacting filter), and never embedded in SSE
  ``inspector_event`` payloads (``sanitize_payload`` redaction).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from typing import Any, Optional, Union

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import __version__
from . import events as ev
from .config import (
    FRONTEND_DIR,
    OXYLABS_BASE_URL,
    Settings,
    install_secret_redaction,
    load_settings,
    validate_base_url,
    validate_reasoning_effort,
)
from .countries import (
    DEFAULT_COUNTRIES,
    ORIGIN_COORDS,
    PRESET_QUERIES,
    STAGES,
    SUPPORTED_COUNTRY_CODES,
    country_meta,
)
from .llm_client import LLMClient
from .oxylabs_client import ApiCounter, OxylabsClient
from .pipeline import AppContext, PipelineRunner
from .runs import RunStore

logger = logging.getLogger("grd.api")

MAX_QUERY_LENGTH = 2048
_VALID_STAGE_VALUES = (0, 1, 2, 3)
_TRUTHY = {"1", "true", "yes", "on"}
_FALSY = {"0", "false", "no", "off", ""}


class SettingsUpdate(BaseModel):
    local_llm_base_url: Optional[str] = None
    local_llm_model: Optional[str] = None
    local_llm_reasoning_effort: Optional[str] = None
    demo_mode: Optional[bool] = None


class StreamRequest(BaseModel):
    query: str
    stage: Optional[int] = 3
    countries: Optional[Union[list[str], str]] = None
    demo_mode: Optional[bool] = None
    mock_llm: Optional[bool] = None


def _parse_bool_param(value: Optional[str], name: str) -> Optional[bool]:
    if value is None:
        return None
    normalized = value.strip().lower()
    if normalized in _TRUTHY:
        return True
    if normalized in _FALSY:
        return False
    raise HTTPException(status_code=400, detail=f"{name} must be a boolean (true/false)")


def create_app(
    *,
    settings: Optional[Settings] = None,
    oxylabs_transport: Optional[Any] = None,
    llm_transport: Optional[Any] = None,
) -> FastAPI:
    """Application factory. Tests inject dummy-key settings + mock transports."""
    settings = settings if settings is not None else load_settings()
    ctx = AppContext(
        settings=settings,
        counter=ApiCounter(),
        runs=RunStore(),
        oxylabs_transport=oxylabs_transport,
        llm_transport=llm_transport,
    )
    app = FastAPI(
        title="Global Reality Diff",
        version=__version__,
        description=(
            "How the same web query looks across 5 countries simultaneously — "
            "Oxylabs Web API + local Qwen4 (SGLang) multimodal synthesis."
        ),
    )
    app.state.ctx = ctx
    install_secret_redaction(settings.secrets)
    runner = PipelineRunner(ctx)
    background_tasks: set[asyncio.Task] = set()

    # ------------------------------------------------------------------ utils
    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        return {"status": "ok", "app": "global-reality-diff", "version": __version__}

    @app.get("/api/config")
    async def get_config() -> dict[str, Any]:
        """Non-secret runtime config: presets, country metadata, counters, flags."""
        return {
            "app": "global-reality-diff",
            "version": __version__,
            "settings": ctx.settings.public_dict(),
            "preset_queries": PRESET_QUERIES,
            "default_countries": DEFAULT_COUNTRIES,
            "countries": [country_meta(code) for code in SUPPORTED_COUNTRY_CODES],
            "origin": ORIGIN_COORDS,
            "stages": STAGES,
            "oxylabs_base_url": OXYLABS_BASE_URL,
            "counter": ctx.counter.snapshot(),
            "max_query_length": MAX_QUERY_LENGTH,
            "supported_countries": SUPPORTED_COUNTRY_CODES,
        }

    @app.post("/api/settings")
    async def update_settings(update: SettingsUpdate) -> dict[str, Any]:
        """Update non-secret runtime settings live, in memory. Secrets are
        intentionally not updatable/returnable through this endpoint."""
        current = ctx.settings
        try:
            if update.local_llm_base_url is not None:
                base = validate_base_url(update.local_llm_base_url)
                if current.local_llm_api_key_configured and base != current.local_llm_base_url:
                    raise ValueError("With an LLM key set, change LOCAL_LLM_BASE_URL on the server and restart.")
                current.local_llm_base_url = base
            if update.local_llm_model is not None:
                model = update.local_llm_model.strip()
                if not model or len(model) > 200:
                    raise ValueError("local_llm_model must be 1-200 characters")
                current.local_llm_model = model
            if update.local_llm_reasoning_effort is not None:
                current.local_llm_reasoning_effort = validate_reasoning_effort(
                    update.local_llm_reasoning_effort
                )
            if update.demo_mode is not None:
                current.demo_mode = bool(update.demo_mode)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        logger.info("settings updated: %s", current.public_dict())
        return {"ok": True, "settings": current.public_dict()}

    @app.post("/api/test-connection")
    async def test_connection() -> dict[str, Any]:
        """Independently verify the local LLM and Oxylabs — without secrets.

        LLM: GET <base_url>/models (bearer auth if configured).
        Oxylabs: GET /v1/scrapers discovery endpoint (burns no credits).
        """
        current = ctx.settings
        result: dict[str, Any] = {"ok": False, "llm": None, "oxylabs": None}

        llm = LLMClient(
            current.local_llm_base_url,
            current.local_llm_api_key,
            model=current.local_llm_model,
            transport=ctx.llm_transport,
            timeout=15.0,
        )
        try:
            listing = await llm.list_models()
        finally:
            await llm.aclose()
        models = listing.get("models", [])
        available = current.local_llm_model in models
        status = listing.get("status", "error")
        if status == "ok":
            status = "ok" if available else "model_not_found"
        result["llm"] = {
            "status": status,
            "base_url": current.local_llm_base_url,
            "model": current.local_llm_model,
            "model_available": available,
            "latency_ms": listing.get("latency_ms"),
            "models_seen": len(models),
            "detail": listing.get("detail"),
        }

        if current.oxylabs_configured:
            ox = OxylabsClient(
                current.oxylabs_web_api_key,
                transport=ctx.oxylabs_transport,
                counter=ctx.counter,
            )
            try:
                result["oxylabs"] = await ox.check_connection()
            finally:
                await ox.aclose()
        else:
            result["oxylabs"] = {
                "status": "unconfigured",
                "detail": "OXYLABS_WEB_API_KEY is not set",
            }

        result["ok"] = result["llm"]["status"] == "ok" or result["oxylabs"]["status"] in (
            "ok",
            "unconfigured",
        )
        return result

    @app.post("/api/session/reset-counter")
    async def reset_counter() -> dict[str, Any]:
        ctx.counter.reset()
        return {"ok": True, "counter": ctx.counter.snapshot()}

    # ------------------------------------------------------------- SSE stream
    def _parse_stream_params(
        raw_query: Optional[str],
        raw_stage: Any,
        raw_countries: Any,
        raw_demo: Optional[bool],
        raw_mock: Optional[bool],
    ) -> dict[str, Any]:
        query = (raw_query or "").strip()
        if not query:
            raise HTTPException(status_code=400, detail="query is required")
        if len(query) > MAX_QUERY_LENGTH:
            raise HTTPException(
                status_code=400, detail=f"query must be <= {MAX_QUERY_LENGTH} characters"
            )
        try:
            stage = 3 if raw_stage is None else int(raw_stage)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="stage must be an integer 0-3")
        if stage not in _VALID_STAGE_VALUES:
            raise HTTPException(status_code=400, detail="stage must be 0, 1, 2, or 3")

        if raw_countries is None:
            codes: list[str] = list(DEFAULT_COUNTRIES)
        elif isinstance(raw_countries, str):
            codes = [c.strip().upper() for c in raw_countries.split(",") if c.strip()]
        else:
            codes = [str(c).strip().upper() for c in raw_countries if str(c).strip()]
        if not codes:
            codes = list(DEFAULT_COUNTRIES)
        unknown = [c for c in codes if c not in SUPPORTED_COUNTRY_CODES]
        if unknown:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"unsupported country codes: {', '.join(unknown)}; "
                    f"supported: {', '.join(SUPPORTED_COUNTRY_CODES)}"
                ),
            )
        seen: set[str] = set()
        ordered: list[str] = []
        for code in codes:
            if code not in seen:
                seen.add(code)
                ordered.append(code)

        demo_mode = ctx.settings.demo_mode if raw_demo is None else bool(raw_demo)
        if stage >= 1 and not demo_mode and not ctx.settings.oxylabs_configured:
            raise HTTPException(
                status_code=400,
                detail=(
                    "Oxylabs is not configured: set OXYLABS_WEB_API_KEY in .env "
                    "or pass demo_mode=true"
                ),
            )
        return {
            "query": query,
            "stage": stage,
            "countries": ordered,
            "demo_mode": demo_mode,
            "mock_llm": demo_mode if raw_mock is None else bool(raw_mock),
        }

    async def _open_stream(params: dict[str, Any]) -> StreamingResponse:
        run_id = f"run_{uuid.uuid4().hex[:12]}"
        queue: asyncio.Queue[Any] = asyncio.Queue()
        task = asyncio.create_task(
            runner.run(run_id=run_id, queue=queue, **params)
        )
        background_tasks.add(task)
        task.add_done_callback(background_tasks.discard)

        async def event_generator():
            get_task = asyncio.create_task(queue.get())
            try:
                while True:
                    done, _ = await asyncio.wait({get_task}, timeout=15.0)
                    if not done:
                        yield ev.sse_comment()  # heartbeat keeps proxies happy
                        continue
                    item = get_task.result()
                    get_task = asyncio.create_task(queue.get())
                    if item is ev.STREAM_END:
                        break
                    yield ev.sse_format(item["event"], item["data"])
            finally:
                if not get_task.done():
                    get_task.cancel()
                if not task.done():
                    task.cancel()
                with contextlib.suppress(BaseException):
                    await task

        headers = {
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
            "X-Run-Id": run_id,
        }
        return StreamingResponse(
            event_generator(), media_type="text/event-stream", headers=headers
        )

    @app.get("/api/diff/stream")
    async def diff_stream_get(request: Request) -> StreamingResponse:
        """GET variant — standard browser ``EventSource`` works effortlessly."""
        qp = request.query_params
        params = _parse_stream_params(
            qp.get("query"),
            qp.get("stage"),
            qp.get("countries"),
            _parse_bool_param(qp.get("demo_mode"), "demo_mode") if qp.get("demo_mode") is not None else None,
            _parse_bool_param(qp.get("mock_llm"), "mock_llm") if qp.get("mock_llm") is not None else None,
        )
        return await _open_stream(params)

    @app.post("/api/diff/stream")
    async def diff_stream_post(body: StreamRequest) -> StreamingResponse:
        """POST variant with the same semantics (JSON body)."""
        params = _parse_stream_params(
            body.query, body.stage, body.countries, body.demo_mode, body.mock_llm
        )
        return await _open_stream(params)

    # ------------------------------------------------------- screenshot serving
    @app.get("/api/runs/{run_id}/screenshots/{country}")
    async def get_screenshot(run_id: str, country: str) -> Response:
        """Full-resolution Stage-3 screenshot for the Visual Proof Strip /
        zoom lightbox (the LLM only ever sees the downscaled JPEG copy)."""
        code = country.strip().upper()
        run = ctx.runs.get(run_id)
        if run is None or code not in run.screenshots:
            raise HTTPException(status_code=404, detail="screenshot not found for this run/country")
        data = run.screenshots[code]
        meta = run.screenshot_meta.get(code, {})
        content_type = meta.get("content_type") or "image/png"
        return Response(
            content=data,
            media_type=content_type,
            headers={
                "Cache-Control": "private, max-age=3600",
                "X-Run-Id": run_id,
                "X-Country": code,
                "Content-Disposition": f'inline; filename="{run_id}_{code}.png"',
            },
        )

    # ------------------------------------------------------------ error policy
    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception):
        # Never leak exception internals (which could contain secrets) to clients.
        logger.error(
            "unhandled error on %s %s", request.method, request.url.path, exc_info=True
        )
        return JSONResponse(
            status_code=500,
            content={"error": "internal_error", "detail": "An internal error occurred; see server logs."},
        )

    # Serve the dashboard from the same origin as the API.
    # Mounted LAST so /api/* routes always win.
    if FRONTEND_DIR.exists():
        app.mount("/", StaticFiles(directory=str(FRONTEND_DIR), html=True), name="frontend")

    return app
