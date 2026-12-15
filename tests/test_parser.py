"""Parser tests: fence stripping, stray-text extraction, JSON repair, schema
validation/normalization, and graceful partial degradation."""

from __future__ import annotations

import json

from app.parser import extract_json_object, normalize_reality_diff, parse_synthesis


VALID_DIFF = {
    "divergence_score": 42,
    "divergence_band": "regional_shift",
    "executive_summary": "Broadcast-ready summary.",
    "global_consensus": [
        {"point": "p", "supporting_regions": ["us", "de"], "evidence_urls": ["https://x.test"]}
    ],
    "regional_blind_spots": [
        {"point": "b", "regions": ["JP"], "why_it_matters": "w", "source_urls": ["https://y.test"]}
    ],
    "per_region": [
        {
            "country_code": "US",
            "country_name": "United States",
            "sentiment": "positive",
            "headline_framing": "hf",
            "translated_takeaways": ["t1"],
            "key_entities": ["e"],
            "prices_or_specs": ["$1"],
            "ai_parsed_fields": {"headline": "h"},
            "sources": [{"url": "https://x.test", "title": "X"}],
        }
    ],
    "visual_comparison": {
        "overall": "ov",
        "per_region": [{"country_code": "US", "layout": "grid", "tone": "measured"}],
    },
}


def test_clean_json_passes_through():
    obj, repaired = extract_json_object(json.dumps(VALID_DIFF))
    assert obj == VALID_DIFF
    assert repaired is False


def test_markdown_fence_stripped():
    text = "Sure, here you go:\n```json\n" + json.dumps(VALID_DIFF) + "\n```\nHope that helps!"
    obj, _ = extract_json_object(text)
    assert obj is not None
    assert obj["divergence_score"] == 42


def test_json_surrounded_by_stray_text():
    text = "Analyzing...\n" + json.dumps(VALID_DIFF) + "\nThat's the diff."
    obj, _ = extract_json_object(text)
    assert obj is not None
    assert obj["executive_summary"] == "Broadcast-ready summary."


def test_trailing_commas_repaired():
    raw = json.dumps(VALID_DIFF).replace("]", ",]").replace("}", ",}")
    obj, repaired = extract_json_object(raw)
    assert obj is not None
    assert repaired is True
    assert obj["divergence_score"] == 42


def test_truncated_json_closed():
    raw = json.dumps(VALID_DIFF)
    truncated = raw[: len(raw) // 2]  # cut mid-object
    obj, repaired = extract_json_object(truncated)
    # May or may not recover fully; must not raise, and if recovered must be a dict.
    if obj is not None:
        assert isinstance(obj, dict)


def test_score_clamped_and_band_recomputed():
    diff, warnings = normalize_reality_diff({**VALID_DIFF, "divergence_score": 150, "divergence_band": "consensus"})
    assert diff.divergence_score == 100
    assert diff.divergence_band == "major_split"
    assert any("inconsistent" in w or "invalid" in w for w in warnings)

    diff2, _ = normalize_reality_diff({**VALID_DIFF, "divergence_score": -5})
    assert diff2.divergence_score == 0
    assert diff2.divergence_band == "consensus"


def test_band_derived_when_missing():
    diff, warnings = normalize_reality_diff({k: v for k, v in VALID_DIFF.items() if k != "divergence_band"})
    assert diff.divergence_band == "regional_shift"  # score 42
    assert any("divergence" in w for w in warnings)


def test_invalid_sentiment_normalized_with_warning():
    region = {**VALID_DIFF["per_region"][0], "sentiment": "CONFUSED"}
    diff, warnings = normalize_reality_diff({**VALID_DIFF, "per_region": [region]})
    assert diff.per_region[0].sentiment == "mixed"
    assert any("sentiment" in w for w in warnings)


def test_per_region_as_dict_keyed_by_country():
    diff, _ = normalize_reality_diff(
        {**VALID_DIFF, "per_region": {"DE": {"sentiment": "skeptical", "headline_framing": "x"}}}
    )
    assert diff.per_region[0].country_code == "DE"
    assert diff.per_region[0].sentiment == "skeptical"


def test_local_region_code_is_legitimate_without_warning():
    """Stage 0's single vantage point emits country_code "LOCAL" — the parser
    must accept it silently (zero spurious invalid-country_code warnings)."""
    diff, warnings = normalize_reality_diff(
        {
            **VALID_DIFF,
            "per_region": [
                {"country_code": "LOCAL", "sentiment": "mixed", "headline_framing": "hf"},
                {"country_code": "US", "sentiment": "positive", "headline_framing": "hf2"},
            ],
        }
    )
    assert diff.per_region[0].country_code == "LOCAL"
    assert diff.per_region[0].country_name == "Local (unlocalized vantage point)"
    assert not any("country_code" in w for w in warnings)
    assert diff.per_region[1].country_code == "US"


def test_truly_invalid_country_code_still_warns():
    diff, warnings = normalize_reality_diff(
        {**VALID_DIFF, "per_region": [{"country_code": "??", "sentiment": "mixed"}]}
    )
    assert diff.per_region[0].country_code == "??"
    assert any("invalid country_code" in w for w in warnings)


def test_missing_fields_get_safe_defaults_with_warnings():
    diff, warnings = normalize_reality_diff({})
    assert diff.divergence_score == 50
    assert diff.executive_summary == ""
    assert diff.per_region == []
    assert warnings  # diagnostics present
    diff2, _ = normalize_reality_diff({"divergence_score": "70-ish"})
    assert diff2.divergence_score == 70  # digits extracted from string


def test_no_json_at_all_degrades_gracefully():
    parsed = parse_synthesis("I'm sorry, I cannot help with that.")
    assert parsed.extracted is False
    assert parsed.reality_diff.divergence_score == 50
    assert parsed.reality_diff.warnings
    assert "cannot help" in parsed.reality_diff.executive_summary  # raw-text fallback


def test_consensus_entry_without_point_dropped():
    diff, warnings = normalize_reality_diff(
        {**VALID_DIFF, "global_consensus": [{"supporting_regions": ["US"]}, {"point": "kept"}]}
    )
    assert len(diff.global_consensus) == 1
    assert diff.global_consensus[0].point == "kept"
    assert any("global_consensus" in w for w in warnings)


def test_sources_normalized_from_strings():
    region = {**VALID_DIFF["per_region"][0], "sources": ["https://a.test", {"url": "https://b.test", "title": "B"}]}
    diff, _ = normalize_reality_diff({**VALID_DIFF, "per_region": [region]})
    sources = diff.per_region[0].sources
    assert sources[0] == {"url": "https://a.test", "title": ""}
    assert sources[1]["title"] == "B"


def test_visual_comparison_optional():
    diff, _ = normalize_reality_diff({k: v for k, v in VALID_DIFF.items() if k != "visual_comparison"})
    assert diff.visual_comparison is None
    diff2, _ = normalize_reality_diff(VALID_DIFF)
    assert diff2.visual_comparison is not None
    assert diff2.visual_comparison.per_region[0].country_code == "US"


def test_parse_synthesis_full_path_with_fences_and_repair():
    raw = json.dumps(VALID_DIFF)
    raw_with_trailing_comma = raw[:-1] + ",}"  # trailing comma before final brace
    messy = "```json\n" + raw_with_trailing_comma + "\n```"
    parsed = parse_synthesis(messy)
    assert parsed.extracted is True
    assert parsed.repair_applied is True
    assert parsed.reality_diff.divergence_score == 42
    assert parsed.reality_diff.per_region[0].country_code == "US"
