"""Cross-region URL target selection, deduplication, and fallback ranking.

Why this exists
---------------
When running the same query across 5+ countries simultaneously, naive
"always scrape results[0]" selection suffers from two real-world failure modes:

1. **Global homogenization (the Wikipedia problem):** On broad topics like
   *"Is AI in a bubble?"*, the exact same global reference page (e.g.
   ``en.wikipedia.org``) frequently ranks #1 across multiple English-speaking
   and international locales. Scraping it repeatedly produces identical pages
   and identical screenshots, masking genuine regional journalism.
2. **Single-URL fragility:** If a country's #1 result is an unscrapeable URL
   (PDF, video player, walled social site) or a target rejected by Oxylabs
   ``/v1/scrape`` (HTTP 400/408/5xx), failing immediately drops the entire
   country even when results #2..#8 are healthy local articles.

This module coordinates candidate selection *across* all countries once
parallel ``/v1/search`` calls finish, assigning each country an ordered,
cross-region-deduplicated fallback queue that prioritizes local publications
and unique regional perspectives.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Optional
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from .oxylabs_client import SearchResponse, SearchResult

# Common two-level public suffixes so registrable domains stay distinct
# (e.g. drive.com.au vs news.com.au, carview.co.jp vs impress.co.jp).
_MULTI_PART_TLDS: frozenset[str] = frozenset(
    {
        "co.uk", "org.uk", "gov.uk", "ac.uk", "me.uk",
        "com.au", "net.au", "org.au", "gov.au", "edu.au",
        "com.br", "org.br", "gov.br", "net.br",
        "co.jp", "ne.jp", "or.jp", "go.jp", "ac.jp",
        "co.in", "org.in", "gov.in", "net.in", "nic.in", "ac.in",
        "com.sg", "org.sg", "gov.sg", "edu.sg",
        "com.mx", "org.mx", "gob.mx", "edu.mx",
    }
)

_TRACKING_PARAMS: frozenset[str] = frozenset(
    {
        "fbclid", "gclid", "mc_cid", "mc_eid", "ref", "ref_src",
        "srsltid", "ved", "usg", "igshid", "si",
    }
)

_UNSCRAPEABLE_EXTENSIONS: tuple[str, ...] = (
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".zip", ".rar", ".7z", ".gz", ".tar",
    ".mp4", ".mp3", ".mov", ".avi", ".webm",
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg",
)

_UNSCRAPEABLE_HOSTS: frozenset[str] = frozenset(
    {
        "youtube.com", "youtu.be", "tiktok.com", "instagram.com",
        "facebook.com", "fb.com", "x.com", "twitter.com",
        "linkedin.com", "pinterest.com", "vimeo.com", "dailymotion.com",
    }
)

_GLOBAL_REFERENCE_DOMAINS: frozenset[str] = frozenset(
    {
        "wikipedia.org", "wikimedia.org", "wiktionary.org", "wikidata.org",
        "britannica.com", "dictionary.com", "merriam-webster.com",
        "wikihow.com", "quora.com",
    }
)

# Country code -> expected ccTLD suffixes (checked against full host).
_COUNTRY_TLDS: dict[str, tuple[str, ...]] = {
    "US": (".us", ".gov"),
    "DE": (".de",),
    "JP": (".jp",),
    "AU": (".au",),
    "BR": (".br",),
    "GB": (".uk",),
    "SG": (".sg",),
    "MX": (".mx",),
    "IN": (".in",),
}

# All known foreign ccTLDs (used to gently penalize e.g. a .au URL appearing
# in IN results when local Indian sites are available).
_ALL_COUNTRY_TLDS: tuple[str, ...] = (
    ".de", ".jp", ".au", ".br", ".uk", ".sg", ".mx", ".in",
    ".fr", ".es", ".it", ".nl", ".ca", ".nz", ".za", ".kr", ".cn", ".tw",
)

# Well-known regional domains that use .com/.org rather than a ccTLD.
_REGIONAL_HINTS: dict[str, frozenset[str]] = {
    "IN": frozenset(
        {
            "carwale.com", "cardekho.com", "autocarindia.com", "spinny.com",
            "team-bhp.com", "zigwheels.com", "91mobiles.com", "ndtv.com",
            "indiatimes.com", "livemint.com", "moneycontrol.com",
            "hindustantimes.com", "indianexpress.com", "thehindu.com",
            "business-standard.com", "financialexpress.com", "firstpost.com",
        }
    ),
    "AU": frozenset({"afr.com", "smh.com.au", "drive.com.au", "carexpert.com.au", "abc.net.au"}),
    "GB": frozenset({"theguardian.com", "bbc.com", "ft.com", "autocar.co.uk", "whatcar.com", "london.edu"}),
    "DE": frozenset({"spiegel.de", "autobild.de", "heise.de", "handelsblatt.com", "adac.de"}),
    "JP": frozenset({"nikkei.com", "japantimes.co.jp", "carview.jp", "impress.co.jp"}),
    "BR": frozenset({"globo.com", "uol.com.br", "abril.com.br", "folha.uol.com.br", "estadao.com.br"}),
    "SG": frozenset({"straitstimes.com", "channelnewsasia.com", "mothership.sg", "sgcarmart.com"}),
    "MX": frozenset({"milenio.com", "eleconomista.com.mx", "eluniversal.com.mx", "expansion.mx"}),
    "US": frozenset(
        {
            "caranddriver.com", "edmunds.com", "kbb.com", "motortrend.com",
            "nytimes.com", "wsj.com", "bloomberg.com", "cnbc.com",
            "theverge.com", "techcrunch.com", "wired.com", "forbes.com",
            "usnews.com", "consumerreports.org",
        }
    ),
}


@dataclass
class CandidatePick:
    """One ranked scrape candidate for a country, with selection metadata."""

    url: str  # cleaned URL safe to pass to /v1/scrape (fragment stripped)
    original_url: str
    canonical_url: str
    domain: str
    title: str
    search_position: int
    score: float
    reasons: list[str] = field(default_factory=list)


@dataclass
class CountrySelectionPlan:
    """Ordered candidate queue for one country, plus transparency telemetry."""

    country: str
    candidates: list[CandidatePick] = field(default_factory=list)
    skipped_top_url: Optional[str] = None
    skipped_top_reason: Optional[str] = None

    def to_inspector_meta(self, chosen: CandidatePick, attempt_index: int) -> dict[str, Any]:
        meta: dict[str, Any] = {
            "selection_reasons": list(chosen.reasons),
            "search_position": chosen.search_position,
            "candidate_rank": attempt_index,
        }
        if attempt_index > 1:
            meta["fallback_attempt"] = attempt_index
        if self.skipped_top_url and chosen.original_url != self.skipped_top_url:
            meta["skipped_top_reason"] = self.skipped_top_reason or "diversified_regional_pick"
        return meta


def clean_scrape_url(url: str) -> str:
    """Strip URL fragment (``#section``) while preserving path and query."""
    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlparse(raw)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return ""
        return urlunparse((parsed.scheme, parsed.netloc, parsed.path, parsed.params, parsed.query, ""))
    except ValueError:
        return ""


def normalize_url(url: str) -> str:
    """Canonical URL for cross-region deduplication."""
    cleaned = clean_scrape_url(url)
    if not cleaned:
        return ""
    parsed = urlparse(cleaned)
    host = parsed.netloc.lower().split(":")[0]
    for prefix in ("www.", "m.", "amp."):
        if host.startswith(prefix):
            host = host[len(prefix) :]
            break
    path = parsed.path.rstrip("/") or "/"
    filtered_q = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if not k.lower().startswith("utm_") and k.lower() not in _TRACKING_PARAMS
    ]
    query = urlencode(sorted(filtered_q))
    return f"{host}{path}" + (f"?{query}" if query else "")


def extract_domain(url: str) -> str:
    """Extract registrable domain (e.g. ``en.wikipedia.org`` -> ``wikipedia.org``)."""
    try:
        host = (urlparse(url).netloc or "").lower().split(":")[0]
    except ValueError:
        return ""
    for prefix in ("www.", "m.", "amp."):
        if host.startswith(prefix):
            host = host[len(prefix) :]
            break
    parts = [p for p in host.split(".") if p]
    if len(parts) <= 2:
        return host
    last_two = ".".join(parts[-2:])
    if last_two in _MULTI_PART_TLDS and len(parts) >= 3:
        return ".".join(parts[-3:])
    return last_two


def _host_of(url: str) -> str:
    try:
        return (urlparse(url).netloc or "").lower().split(":")[0]
    except ValueError:
        return ""


def is_unscrapeable_url(url: str) -> bool:
    """True for PDFs/binaries or video/walled-social hosts poorly suited for article scrapes."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return True
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return True
    path_lower = (parsed.path or "").lower()
    if any(path_lower.endswith(ext) for ext in _UNSCRAPEABLE_EXTENSIONS):
        return True
    domain = extract_domain(url)
    if domain in _UNSCRAPEABLE_HOSTS:
        return True
    return False


def is_global_reference(url: str) -> bool:
    """True for global encyclopedias/dictionaries that homogenize multi-country diffs."""
    domain = extract_domain(url)
    if domain in _GLOBAL_REFERENCE_DOMAINS:
        return True
    if domain == "cambridge.org" and "/dictionary/" in (urlparse(url).path or "").lower():
        return True
    return False


def _matches_country_locality(url: str, country_code: str) -> tuple[bool, bool]:
    """Return ``(is_local, is_foreign_cctld)`` for ``url`` relative to ``country_code``."""
    cc = (country_code or "").upper()
    host = _host_of(url)
    domain = extract_domain(url)
    local_tlds = _COUNTRY_TLDS.get(cc, ())
    if any(host.endswith(tld) for tld in local_tlds):
        return (True, False)
    if domain in _REGIONAL_HINTS.get(cc, frozenset()):
        return (True, False)
    # Check if host clearly belongs to a *different* country's ccTLD.
    for tld in _ALL_COUNTRY_TLDS:
        if host.endswith(tld) and tld not in local_tlds:
            return (False, True)
    return (False, False)


def _base_score_candidate(
    result: SearchResult,
    *,
    rank_idx: int,
    country: str,
    url_freq: Counter[str],
    domain_freq: Counter[str],
    multi_country: bool,
) -> Optional[CandidatePick]:
    scrape_url = clean_scrape_url(result.url)
    if not scrape_url:
        return None
    canonical = normalize_url(scrape_url)
    domain = extract_domain(scrape_url)
    pos = result.position if result.position is not None else (rank_idx + 1)

    # Gentle relevance curve so rank #1..#3 keep an edge among equally local articles.
    score = max(0.0, 16.0 - (rank_idx * 2.0))
    reasons: list[str] = []

    if is_unscrapeable_url(scrape_url):
        score -= 130.0
        reasons.append("penalized_unscrapeable")

    if is_global_reference(scrape_url):
        score -= 70.0
        reasons.append("penalized_global_reference")

    is_local, is_foreign = _matches_country_locality(scrape_url, country)
    if is_local:
        score += 38.0
        reasons.append("local_outlet")
    elif is_foreign:
        score -= 24.0
        reasons.append("foreign_cctld")

    if multi_country:
        uf = url_freq.get(canonical, 1)
        df = domain_freq.get(domain, 1)
        if uf == 1:
            score += 30.0
            reasons.append("unique_regional_url")
        elif uf == 2:
            score -= 18.0
            reasons.append("shared_across_2_regions")
        else:
            score -= 42.0
            reasons.append(f"global_dup_{uf}_regions")

        if df == 1 and "unique_regional_url" not in reasons:
            score += 12.0
            reasons.append("unique_domain")
        elif df >= 3 and domain not in _GLOBAL_REFERENCE_DOMAINS:
            score -= 14.0

    return CandidatePick(
        url=scrape_url,
        original_url=result.url,
        canonical_url=canonical,
        domain=domain,
        title=result.title or "",
        search_position=pos,
        score=score,
        reasons=reasons,
    )


def build_regional_selection_plans(
    search_by_country: dict[str, SearchResponse],
    countries: list[str],
    *,
    primary_slots: int = 1,
) -> dict[str, CountrySelectionPlan]:
    """Coordinate URL selection across all countries to maximize regional diversity.

    * Counts URL & domain frequencies across all countries' search results.
    * Assigns primary scrape slots round-robin across countries so no two
      countries claim the same URL or root domain whenever unique local
      alternatives exist.
    * Appends the remaining deduplicated results for each country as an ordered
      fallback queue in case a primary URL returns HTTP 400 / 408 / 5xx.
    """
    active_countries = [cc for cc in countries if cc in search_by_country]
    multi_country = len(active_countries) > 1

    # Count in how many DISTINCT countries each canonical URL and root domain appears.
    url_freq: Counter[str] = Counter()
    domain_freq: Counter[str] = Counter()
    for cc in active_countries:
        seen_u: set[str] = set()
        seen_d: set[str] = set()
        for res in search_by_country[cc].results:
            cu = normalize_url(res.url)
            if not cu:
                continue
            dom = extract_domain(res.url)
            if cu not in seen_u:
                seen_u.add(cu)
                url_freq[cu] += 1
            if dom and dom not in seen_d:
                seen_d.add(dom)
                domain_freq[dom] += 1

    # Build deduplicated per-country candidate pools.
    pools: dict[str, list[CandidatePick]] = {}
    top_original: dict[str, Optional[str]] = {}
    for cc in active_countries:
        resp = search_by_country[cc]
        top_original[cc] = next((r.url for r in resp.results if clean_scrape_url(r.url)), None)
        seen_local: set[str] = set()
        items: list[CandidatePick] = []
        for idx, res in enumerate(resp.results):
            pick = _base_score_candidate(
                res,
                rank_idx=idx,
                country=cc,
                url_freq=url_freq,
                domain_freq=domain_freq,
                multi_country=multi_country,
            )
            if pick is None or pick.canonical_url in seen_local:
                continue
            seen_local.add(pick.canonical_url)
            items.append(pick)
        pools[cc] = items

    # Assign primary slots round-robin, prioritizing countries with fewer clean
    # local options? Keeping deterministic country order is transparent and
    # predictable, while penalizing already-claimed URLs (-95) & domains (-48).
    claimed_urls: set[str] = set()
    claimed_domains: set[str] = set()
    chosen_by_country: dict[str, list[CandidatePick]] = {cc: [] for cc in active_countries}
    remaining_by_country: dict[str, list[CandidatePick]] = {
        cc: list(pools[cc]) for cc in active_countries
    }

    for slot in range(max(1, primary_slots)):
        for cc in active_countries:
            rem = remaining_by_country[cc]
            if not rem:
                continue
            local_domains = {p.domain for p in chosen_by_country[cc]}

            def _effective_score(p: CandidatePick) -> float:
                s = p.score
                if p.canonical_url in claimed_urls:
                    s -= 95.0
                if p.domain in claimed_domains:
                    s -= 48.0
                if p.domain in local_domains:
                    # Within the same country (Stage 2 scraping 2 docs), prefer 2 different sites!
                    s -= 35.0
                return s

            best = max(rem, key=_effective_score)
            rem.remove(best)

            reasons = list(best.reasons)
            if best.canonical_url not in claimed_urls and multi_country:
                if "unique_regional_url" not in reasons:
                    reasons.append("deduped_across_regions")
            elif best.canonical_url in claimed_urls:
                reasons.append("shared_fallback_only_option")

            final_pick = CandidatePick(
                url=best.url,
                original_url=best.original_url,
                canonical_url=best.canonical_url,
                domain=best.domain,
                title=best.title,
                search_position=best.search_position,
                score=_effective_score(best),
                reasons=reasons,
            )
            chosen_by_country[cc].append(final_pick)
            claimed_urls.add(best.canonical_url)
            if best.domain:
                claimed_domains.add(best.domain)

    # Append remaining candidates in descending score order as fallback backups.
    plans: dict[str, CountrySelectionPlan] = {}
    for cc in active_countries:
        backups = sorted(
            remaining_by_country[cc],
            key=lambda p: (
                p.score
                - (95.0 if p.canonical_url in claimed_urls else 0.0)
                - (35.0 if p.domain in claimed_domains else 0.0)
            ),
            reverse=True,
        )
        ordered = chosen_by_country[cc] + backups
        top_url = top_original.get(cc)
        skipped_reason: Optional[str] = None
        if top_url and ordered and ordered[0].original_url != top_url:
            if is_global_reference(top_url):
                skipped_reason = "avoided_global_reference_wikipedia"
            elif is_unscrapeable_url(top_url):
                skipped_reason = "skipped_unscrapeable_top_url"
            elif normalize_url(top_url) in claimed_urls or url_freq.get(normalize_url(top_url), 0) > 1:
                skipped_reason = "avoided_cross_region_duplicate"
            else:
                skipped_reason = "preferred_local_regional_source"

        plans[cc] = CountrySelectionPlan(
            country=cc,
            candidates=ordered,
            skipped_top_url=top_url,
            skipped_top_reason=skipped_reason,
        )

    return plans
