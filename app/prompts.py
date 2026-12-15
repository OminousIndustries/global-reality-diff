"""Prompt templates for Qwen4 structured synthesis across the four stages."""

from __future__ import annotations

from typing import Any, Optional

from .countries import country_name

SNIPPET_MAX_CHARS = 500
MARKDOWN_MAX_CHARS = 4000

SYSTEM_PROMPT = """You are Global Reality Diff, an intelligence synthesis engine for a broadcast news dashboard.
You receive web search results, page content, and (for visual analysis) website screenshots collected from the SAME query across multiple countries simultaneously.
Your job: produce a strict JSON "reality diff" describing how coverage diverges across regions.

Return ONLY one valid JSON object. No markdown fences, no commentary before or after.
Required schema:
{
  "divergence_score": <integer 0-100: 0 = identical worldwide, 100 = completely separate realities>,
  "divergence_band": "consensus" (0-30) | "regional_shift" (31-65) | "major_split" (66-100),
  "executive_summary": "<1-2 sentence broadcast-ready headline summary>",
  "global_consensus": [{"point": "...", "supporting_regions": ["US", "DE"], "evidence_urls": ["https://..."]}],
  "regional_blind_spots": [{"point": "...", "regions": ["JP"], "why_it_matters": "...", "source_urls": ["https://..."]}],
  "per_region": [{"country_code": "US", "country_name": "United States", "sentiment": "positive|mixed|skeptical|negative|blocked", "headline_framing": "...", "translated_takeaways": ["..."], "key_entities": ["..."], "prices_or_specs": ["..."], "ai_parsed_fields": {}, "sources": [{"url": "...", "title": "..."}]}],
  "visual_comparison": {"overall": "...", "per_region": [{"country_code": "US", "layout": "...", "imagery": "...", "brands_products": "...", "pricing_currency": "...", "localization": "...", "tone": "..."}]}
}

Hard rules:
- divergence_band MUST be consistent with divergence_score (0-30 consensus, 31-65 regional_shift, 66-100 major_split).
- Every claim must trace to the provided sources; never invent facts. If data is missing for a region, say so explicitly.
- Include a per_region entry for EVERY country listed in the input.
- Keep executive_summary broadcast-ready: one or two punchy sentences.
- visual_comparison is required only when screenshots are attached; otherwise omit the key.
"""

VISION_ADDENDUM = """
You are ALSO given website screenshots — one per region, in the country order listed in the text.
Compare the VISUAL reality: layout structure, imagery, featured brands/products, pricing and currency display, localization depth, and overall tone.
Fill "visual_comparison" with an overall note plus one callout per region.
"""

BASELINE_ADDENDUM = """
IMPORTANT: this run captured a SINGLE unlocalized vantage point (no geo proxies, no JavaScript rendering).
Describe what one local vantage point sees and — crucially — what it cannot see: regional pricing, currency, language, local brands, and blocked/bot-walled sources.
per_region must contain exactly ONE entry with country_code "LOCAL" and country_name "Local (unlocalized vantage point)".
Set divergence_score high only in the sense that the true multi-region reality is unreachable from this single viewpoint; explain that in executive_summary.
"""


def _truncate(text: str, limit: int) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + " …[truncated]"


def _format_regions(regions: list[dict[str, Any]]) -> str:
    blocks: list[str] = []
    for region in regions:
        code = region.get("code", "??")
        name = region.get("name") or country_name(code)
        blocks.append(f"### {name} ({code})")
        results = region.get("results") or []
        if results:
            for index, item in enumerate(results, start=1):
                title = _truncate(item.get("title", ""), 200)
                url = item.get("url", "")
                snippet = _truncate(item.get("snippet", ""), SNIPPET_MAX_CHARS)
                line = f"{index}. {title}\n   URL: {url}"
                if snippet:
                    line += f"\n   Snippet: {snippet}"
                blocks.append(line)
        else:
            blocks.append("(no results collected for this region)")
        documents = region.get("documents") or []
        for document in documents:
            blocks.append(f"   --- Page: {document.get('url', '')} ---")
            stats = []
            if document.get("markdown_bytes") is not None:
                stats.append(f"markdown={document['markdown_bytes']}B")
            if document.get("html_bytes"):
                stats.append(f"raw_html={document['html_bytes']}B")
            if document.get("reduction_pct") is not None:
                stats.append(f"reduction={document['reduction_pct']}%")
            if stats:
                blocks.append("   (" + ", ".join(stats) + ")")
            blocks.append(_truncate(document.get("markdown", ""), MARKDOWN_MAX_CHARS))
        ai_parsed = region.get("ai_parsed")
        if isinstance(ai_parsed, dict) and ai_parsed:
            blocks.append(f"   AI-parsed fields from the rendered page: {_truncate(str(ai_parsed), 800)}")
        if region.get("scrape_degraded"):
            reason = _truncate(str(region.get("scrape_error") or "scrape failed"), 200)
            blocks.append(
                f"   [Note: full page/visual scrape unavailable ({reason}); "
                "synthesize from this region's search snippets above without inventing scraped page details.]"
            )
        fetches = region.get("fetches") or []
        for fetch in fetches:
            note = []
            if fetch.get("status") is not None:
                note.append(f"HTTP {fetch['status']}")
            if fetch.get("blocked"):
                note.append("BOT-BLOCKED/CAPTCHA")
            if fetch.get("js_shell"):
                note.append("EMPTY JS SHELL (no server-rendered content)")
            if fetch.get("error"):
                note.append(f"error={fetch['error']}")
            blocks.append(f"   Direct fetch {fetch.get('url', '')}: " + (", ".join(note) or "no data"))
    return "\n".join(blocks)


def build_user_text(
    stage: int,
    query: str,
    regions: list[dict[str, Any]],
    failed_regions: Optional[list[str]] = None,
    extra: Optional[dict[str, Any]] = None,
) -> str:
    extra = extra or {}
    stage_titles = {
        0: "STAGE 0 — BASELINE (single local vantage point, no proxies, no JS)",
        1: "STAGE 1 — GEO-SEARCH (titles + search snippets per country)",
        2: "STAGE 2 — DEEP MARKDOWN (clean scraped page content per country)",
        3: "STAGE 3 — VISUAL PROOF & VISION (screenshots attached + AI-parsed page fields)",
    }
    parts = [
        stage_titles.get(stage, f"STAGE {stage}"),
        f'Query: "{query}"',
        "",
        _format_regions(regions),
    ]
    if failed_regions:
        parts.append("")
        parts.append(
            "Regions with NO data (blocked/failed): " + ", ".join(failed_regions)
            + ". Mention them explicitly where relevant."
        )
    if extra.get("baseline_note"):
        parts.append("")
        parts.append(str(extra["baseline_note"]))
    if stage == 3:
        image_count = extra.get("image_count", 0)
        image_countries = extra.get("image_countries")
        if isinstance(image_countries, list):
            order = ", ".join(str(c) for c in image_countries)
        else:
            order = ", ".join(r.get("code", "?") for r in regions)
        parts.append("")
        if image_count > 0:
            parts.append(
                f"{image_count} screenshot(s) are attached in this message, in exact country order: {order}. "
                "Use them for visual_comparison, highlighting distinct local publications, brands, pricing, and framing."
            )
        else:
            parts.append(
                "No screenshots were captured for this run (all visual scrapes degraded); "
                "synthesize from the per-region search results above and note that visual proof was unavailable."
            )
    parts.append("")
    parts.append("Produce the strict JSON reality diff now.")
    return "\n".join(parts)


def build_system_prompt(stage: int) -> str:
    if stage == 3:
        return SYSTEM_PROMPT + VISION_ADDENDUM
    if stage == 0:
        return SYSTEM_PROMPT + BASELINE_ADDENDUM
    return SYSTEM_PROMPT


def build_stage_messages(
    *,
    stage: int,
    query: str,
    regions: list[dict[str, Any]],
    failed_regions: Optional[list[str]] = None,
    images: Optional[list[str]] = None,
    extra: Optional[dict[str, Any]] = None,
) -> list[dict[str, Any]]:
    """Build the OpenAI-compatible chat messages (text or multimodal)."""
    extra = dict(extra or {})
    user_text = build_user_text(stage, query, regions, failed_regions, extra)
    system = build_system_prompt(stage)
    if stage == 3 and images:
        extra["image_count"] = len(images)
        user_text = build_user_text(stage, query, regions, failed_regions, extra)
        content: list[dict[str, Any]] = [{"type": "text", "text": user_text}]
        for data_uri in images:
            content.append({"type": "image_url", "image_url": {"url": data_uri}})
        return [
            {"role": "system", "content": system},
            {"role": "user", "content": content},
        ]
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user_text},
    ]
