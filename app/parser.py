"""Robust parser for Qwen4's structured JSON synthesis output.

The model is prompted to emit strict JSON, but real LLM output is messy.
This parser:

* strips markdown code fences (```json ... ```),
* extracts JSON even when surrounded by stray text (balanced-brace scan),
* attempts light repair on common formatting issues (trailing commas,
  truncated objects),
* validates/normalizes every field with safe defaults,
* degrades gracefully to partial structured data + diagnostic warnings
  instead of failing the whole run.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Optional, Tuple

from .countries import country_name
from .models import (
    BlindSpot,
    ConsensusPoint,
    RegionAnalysis,
    RealityDiff,
    VALID_BANDS,
    VALID_SENTIMENTS,
    VisualCallout,
    VisualComparison,
    band_for_score,
)

JSON_FENCE_RE = re.compile(r"```[ \t]*(?:json|JSON)?[ \t]*\r?\n?(.*?)(?:```|\Z)", re.DOTALL)

_BAND_SCORE_FALLBACK = {"consensus": 15, "regional_shift": 48, "major_split": 80}


# ---------------------------------------------------------------------------
# JSON extraction & light repair
# ---------------------------------------------------------------------------
def _try_loads(text: str) -> Tuple[Optional[Any], bool]:
    try:
        return json.loads(text), True
    except (json.JSONDecodeError, ValueError):
        return None, False


def _close_truncated(text: str) -> str:
    """Close unbalanced braces/brackets/quotes left by truncated output."""
    stack: list[str] = []
    in_string = False
    escape = False
    for char in text:
        if in_string:
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char in "{[":
            stack.append(char)
        elif char == "}" and stack and stack[-1] == "{":
            stack.pop()
        elif char == "]" and stack and stack[-1] == "[":
            stack.pop()
    if in_string:
        text += '"'
    while stack:
        text += "}" if stack.pop() == "{" else "]"
    return text


def _repair(text: str) -> Tuple[Optional[dict], bool]:
    """Attempt light repairs; returns ``(object_or_None, repaired_flag)``."""
    candidates = [text]
    no_trailing = re.sub(r",(\s*[}\]])", r"\1", text)
    if no_trailing != text:
        candidates.append(no_trailing)
    candidates.append(_close_truncated(text))
    if no_trailing != text:
        candidates.append(_close_truncated(no_trailing))
    for index, candidate in enumerate(candidates):
        obj, ok = _try_loads(candidate)
        if ok and isinstance(obj, dict):
            return obj, index > 0
    return None, False


def _balanced_objects(text: str) -> list[str]:
    """Find every balanced ``{...}`` substring (string-aware), outermost first."""
    found: list[str] = []
    length = len(text)
    index = 0
    while index < length:
        if text[index] != "{":
            index += 1
            continue
        depth = 0
        in_string = False
        escape = False
        end = -1
        for cursor in range(index, length):
            char = text[cursor]
            if in_string:
                if escape:
                    escape = False
                elif char == "\\":
                    escape = True
                elif char == '"':
                    in_string = False
                continue
            if char == '"':
                in_string = True
            elif char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    end = cursor
                    break
        if end >= 0:
            found.append(text[index : end + 1])
            index = end + 1
        else:
            index += 1
    return found


def extract_json_object(text: str) -> Tuple[Optional[dict], bool]:
    """Extract the first plausible JSON object from messy model output.

    Returns ``(object_or_None, repair_applied)``.
    """
    if not isinstance(text, str) or not text.strip():
        return None, False

    stripped = text.strip()
    obj, _ = _try_loads(stripped)
    if isinstance(obj, dict):
        return obj, False

    # Fenced blocks first (most common shape: ```json ... ```).
    for match in JSON_FENCE_RE.finditer(text):
        block = match.group(1).strip()
        if not block:
            continue
        obj, _ = _try_loads(block)
        if isinstance(obj, dict):
            return obj, False
        obj, repaired = _repair(block)
        if obj is not None:
            return obj, repaired

    # Balanced-brace candidates, largest first (the outer object wins).
    candidates = _balanced_objects(text)
    candidates.sort(key=len, reverse=True)
    seen: set[str] = set()
    for candidate in candidates:
        if candidate in seen:
            continue
        seen.add(candidate)
        obj, _ = _try_loads(candidate)
        if isinstance(obj, dict):
            return obj, False
        obj, repaired = _repair(candidate)
        if obj is not None:
            return obj, repaired

    # Last resort: repair the entire text.
    obj, repaired = _repair(text)
    if obj is not None:
        return obj, repaired
    return None, False


# ---------------------------------------------------------------------------
# Normalization helpers
# ---------------------------------------------------------------------------
def _as_str(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if value is None:
        return ""
    return str(value).strip()


def _as_int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        match = re.search(r"-?\d+", value)
        if match:
            return int(match.group())
    return None


def _as_str_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if isinstance(value, list):
        out: list[str] = []
        for item in value:
            text = _as_str(item)
            if text:
                out.append(text)
        return out
    return []


def _as_region_codes(value: Any) -> list[str]:
    codes: list[str] = []
    for item in _as_str_list(value):
        codes.append(item.upper() if len(item) == 2 and item.isalpha() else item)
    return codes


def _normalize_sources(value: Any) -> list[dict[str, str]]:
    sources: list[dict[str, str]] = []
    if not isinstance(value, list):
        return sources
    for item in value:
        if isinstance(item, dict):
            url = _as_str(item.get("url"))
            if url:
                sources.append({"url": url, "title": _as_str(item.get("title"))})
        else:
            text = _as_str(item)
            if text:
                sources.append({"url": text, "title": ""})
    return sources


def _normalize_region(entry: Any, index: int, warnings: list[str]) -> Optional[RegionAnalysis]:
    if not isinstance(entry, dict):
        warnings.append(f"per_region[{index}]: entry is not an object; skipped")
        return None
    code = _as_str(entry.get("country_code") or entry.get("country") or entry.get("code")).upper()
    if code == "LOCAL":
        # Stage 0's single local vantage point is a legitimate region
        # identifier — never warn about it.
        pass
    elif len(code) != 2 or not code.isalpha():
        warnings.append(f"per_region[{index}]: missing/invalid country_code; entry kept best-effort")
        code = (code[:2] or f"R{index}").upper()
    sentiment = _as_str(entry.get("sentiment")).lower()
    if sentiment not in VALID_SENTIMENTS:
        if sentiment:
            warnings.append(f"per_region[{code}]: unknown sentiment '{sentiment}'; normalized to 'mixed'")
        sentiment = "mixed"
    ai_fields = entry.get("ai_parsed_fields")
    if not isinstance(ai_fields, dict):
        if ai_fields is not None:
            warnings.append(f"per_region[{code}]: ai_parsed_fields was not an object; reset to {{}}")
        ai_fields = {}
    name = _as_str(entry.get("country_name")) or (
        "Local (unlocalized vantage point)" if code == "LOCAL" else country_name(code)
    )
    return RegionAnalysis(
        country_code=code,
        country_name=name,
        sentiment=sentiment,
        headline_framing=_as_str(entry.get("headline_framing")),
        translated_takeaways=_as_str_list(entry.get("translated_takeaways")),
        key_entities=_as_str_list(entry.get("key_entities")),
        prices_or_specs=_as_str_list(entry.get("prices_or_specs")),
        ai_parsed_fields=ai_fields,
        sources=_normalize_sources(entry.get("sources")),
    )


def _normalize_visual(value: Any, warnings: list[str]) -> Optional[VisualComparison]:
    if not isinstance(value, dict):
        if value is not None:
            warnings.append("visual_comparison was present but not an object; ignored")
        return None
    callouts: list[VisualCallout] = []
    raw_regions = value.get("per_region")
    if isinstance(raw_regions, list):
        for index, item in enumerate(raw_regions):
            if isinstance(item, dict):
                callouts.append(
                    VisualCallout(
                        country_code=_as_str(item.get("country_code")).upper(),
                        layout=_as_str(item.get("layout")),
                        imagery=_as_str(item.get("imagery")),
                        brands_products=_as_str(item.get("brands_products")),
                        pricing_currency=_as_str(item.get("pricing_currency")),
                        localization=_as_str(item.get("localization")),
                        tone=_as_str(item.get("tone")),
                    )
                )
            else:
                warnings.append(f"visual_comparison.per_region[{index}]: not an object; skipped")
    elif raw_regions is not None:
        warnings.append("visual_comparison.per_region was not a list; ignored")
    return VisualComparison(overall=_as_str(value.get("overall")), per_region=callouts)


def normalize_reality_diff(obj: Any) -> Tuple[RealityDiff, list[str]]:
    """Validate/normalize a raw parsed object into a RealityDiff with defaults."""
    warnings: list[str] = []
    if not isinstance(obj, dict):
        warnings.append("model output was not a JSON object; returning empty diff")
        return RealityDiff(warnings=list(warnings)), warnings

    # -- divergence score / band -----------------------------------------
    score = _as_int(obj.get("divergence_score"))
    raw_band = _as_str(obj.get("divergence_band")).lower()
    if score is None:
        score = _BAND_SCORE_FALLBACK.get(raw_band, 50)
        warnings.append("divergence_score missing or invalid; derived from band/default")
    score = max(0, min(100, score))
    expected_band = band_for_score(score)
    if raw_band not in VALID_BANDS:
        if raw_band:
            warnings.append(f"divergence_band '{raw_band}' invalid; recomputed from score")
        else:
            warnings.append("divergence_band missing; derived from divergence_score")
        band = expected_band
    elif raw_band != expected_band:
        warnings.append(
            f"divergence_band '{raw_band}' inconsistent with score {score}; recomputed to '{expected_band}'"
        )
        band = expected_band
    else:
        band = raw_band

    # -- consensus & blind spots ------------------------------------------
    consensus: list[ConsensusPoint] = []
    raw_consensus = obj.get("global_consensus")
    if isinstance(raw_consensus, list):
        for index, item in enumerate(raw_consensus):
            if not isinstance(item, dict):
                warnings.append(f"global_consensus[{index}]: not an object; skipped")
                continue
            point = _as_str(item.get("point"))
            if not point:
                warnings.append(f"global_consensus[{index}]: empty point; skipped")
                continue
            consensus.append(
                ConsensusPoint(
                    point=point,
                    supporting_regions=_as_region_codes(item.get("supporting_regions")),
                    evidence_urls=_as_str_list(item.get("evidence_urls")),
                )
            )
    elif raw_consensus is not None:
        warnings.append("global_consensus was not a list; ignored")

    blind_spots: list[BlindSpot] = []
    raw_blind = obj.get("regional_blind_spots")
    if isinstance(raw_blind, list):
        for index, item in enumerate(raw_blind):
            if not isinstance(item, dict):
                warnings.append(f"regional_blind_spots[{index}]: not an object; skipped")
                continue
            point = _as_str(item.get("point"))
            if not point:
                warnings.append(f"regional_blind_spots[{index}]: empty point; skipped")
                continue
            blind_spots.append(
                BlindSpot(
                    point=point,
                    regions=_as_region_codes(item.get("regions")),
                    why_it_matters=_as_str(item.get("why_it_matters")),
                    source_urls=_as_str_list(item.get("source_urls")),
                )
            )
    elif raw_blind is not None:
        warnings.append("regional_blind_spots was not a list; ignored")

    # -- per-region ---------------------------------------------------------
    regions: list[RegionAnalysis] = []
    raw_regions = obj.get("per_region")
    if isinstance(raw_regions, dict):
        for position, (key, item) in enumerate(raw_regions.items()):
            if isinstance(item, dict) and not item.get("country_code"):
                item = {**item, "country_code": key}
            region = _normalize_region(item, position, warnings)
            if region is not None:
                regions.append(region)
    elif isinstance(raw_regions, list):
        for position, item in enumerate(raw_regions):
            region = _normalize_region(item, position, warnings)
            if region is not None:
                regions.append(region)
    elif raw_regions is not None:
        warnings.append("per_region was neither a list nor an object; ignored")

    visual = _normalize_visual(obj.get("visual_comparison"), warnings)

    diff = RealityDiff(
        divergence_score=score,
        divergence_band=band,
        executive_summary=_as_str(obj.get("executive_summary")),
        global_consensus=consensus,
        regional_blind_spots=blind_spots,
        per_region=regions,
        visual_comparison=visual,
        warnings=warnings,
    )
    return diff, warnings


@dataclass
class SynthesisParse:
    reality_diff: RealityDiff
    warnings: list[str] = field(default_factory=list)
    repair_applied: bool = False
    extracted: bool = False


def parse_synthesis(text: str) -> SynthesisParse:
    """Full pipeline: extract JSON from messy text, normalize, degrade safely."""
    obj, repair_applied = extract_json_object(text)
    if obj is None:
        warnings = ["no JSON object found in model output; synthesized empty diff"]
        fallback_summary = ""
        if isinstance(text, str) and text.strip():
            fallback_summary = text.strip()[:300]
            warnings.append("executive_summary fell back to a raw text excerpt")
        diff = RealityDiff(
            executive_summary=fallback_summary,
            warnings=warnings + ["model output could not be parsed as structured JSON"],
        )
        return SynthesisParse(diff, warnings, repair_applied, False)
    diff, warnings = normalize_reality_diff(obj)
    return SynthesisParse(diff, warnings, repair_applied, True)
