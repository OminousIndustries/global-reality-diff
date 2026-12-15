"""Pydantic schemas for the structured "Reality Diff" synthesis output."""

from __future__ import annotations

from typing import Any, Optional

from pydantic import BaseModel, Field

VALID_SENTIMENTS: tuple[str, ...] = (
    "positive",
    "mixed",
    "skeptical",
    "negative",
    "blocked",
)

VALID_BANDS: tuple[str, ...] = ("consensus", "regional_shift", "major_split")

# divergence_band boundaries (inclusive): 0-30 consensus, 31-65 regional_shift,
# 66-100 major_split.
BAND_RANGES: tuple[tuple[int, int, str], ...] = (
    (0, 30, "consensus"),
    (31, 65, "regional_shift"),
    (66, 100, "major_split"),
)


def band_for_score(score: int) -> str:
    for low, high, name in BAND_RANGES:
        if low <= score <= high:
            return name
    return "regional_shift"


class ConsensusPoint(BaseModel):
    point: str = ""
    supporting_regions: list[str] = Field(default_factory=list)
    evidence_urls: list[str] = Field(default_factory=list)


class BlindSpot(BaseModel):
    point: str = ""
    regions: list[str] = Field(default_factory=list)
    why_it_matters: str = ""
    source_urls: list[str] = Field(default_factory=list)


class RegionAnalysis(BaseModel):
    country_code: str
    country_name: str = ""
    sentiment: str = "mixed"
    headline_framing: str = ""
    translated_takeaways: list[str] = Field(default_factory=list)
    key_entities: list[str] = Field(default_factory=list)
    prices_or_specs: list[str] = Field(default_factory=list)
    ai_parsed_fields: dict[str, Any] = Field(default_factory=dict)
    sources: list[dict[str, Any]] = Field(default_factory=list)


class VisualCallout(BaseModel):
    country_code: str = ""
    layout: str = ""
    imagery: str = ""
    brands_products: str = ""
    pricing_currency: str = ""
    localization: str = ""
    tone: str = ""


class VisualComparison(BaseModel):
    overall: str = ""
    per_region: list[VisualCallout] = Field(default_factory=list)


class RealityDiff(BaseModel):
    """The full validated intelligence-diff payload emitted on synthesis."""

    divergence_score: int = Field(50, ge=0, le=100)
    divergence_band: str = "regional_shift"
    executive_summary: str = ""
    global_consensus: list[ConsensusPoint] = Field(default_factory=list)
    regional_blind_spots: list[BlindSpot] = Field(default_factory=list)
    per_region: list[RegionAnalysis] = Field(default_factory=list)
    visual_comparison: Optional[VisualComparison] = None
    warnings: list[str] = Field(default_factory=list)
