"""Country pool, preset queries, and map metadata for Global Reality Diff.

Default active pool: US, DE, JP, AU, BR.
Additional selectable: GB, SG, MX, IN.

Each country carries representative-city lat/lon coordinates for the
hero world map, plus the US East Coast origin coordinate the map arcs render
from.
"""

from __future__ import annotations

from typing import Any

# US East Coast origin (Washington, D.C.) — the "home vantage point" the
# world-map arcs radiate from.
ORIGIN_COORDS: dict[str, Any] = {
    "name": "US East Coast (origin)",
    "lat": 38.8977,
    "lon": -77.0365,
}

# name/city/lat/lon/active/language/currency/currency_symbol per country.
COUNTRY_POOL: dict[str, dict[str, Any]] = {
    "US": {
        "name": "United States",
        "city": "New York",
        "lat": 40.7128,
        "lon": -74.0060,
        "active": True,
        "language": "English",
        "currency": "USD",
        "currency_symbol": "$",
    },
    "DE": {
        "name": "Germany",
        "city": "Berlin",
        "lat": 52.5200,
        "lon": 13.4050,
        "active": True,
        "language": "German",
        "currency": "EUR",
        "currency_symbol": "€",
    },
    "JP": {
        "name": "Japan",
        "city": "Tokyo",
        "lat": 35.6762,
        "lon": 139.6503,
        "active": True,
        "language": "Japanese",
        "currency": "JPY",
        "currency_symbol": "¥",
    },
    "AU": {
        "name": "Australia",
        "city": "Sydney",
        "lat": -33.8688,
        "lon": 151.2093,
        "active": True,
        "language": "English",
        "currency": "AUD",
        "currency_symbol": "AU$",
    },
    "BR": {
        "name": "Brazil",
        "city": "São Paulo",
        "lat": -23.5505,
        "lon": -46.6333,
        "active": True,
        "language": "Portuguese",
        "currency": "BRL",
        "currency_symbol": "R$",
    },
    "GB": {
        "name": "United Kingdom",
        "city": "London",
        "lat": 51.5072,
        "lon": -0.1276,
        "active": False,
        "language": "English",
        "currency": "GBP",
        "currency_symbol": "£",
    },
    "SG": {
        "name": "Singapore",
        "city": "Singapore",
        "lat": 1.3521,
        "lon": 103.8198,
        "active": False,
        "language": "English",
        "currency": "SGD",
        "currency_symbol": "S$",
    },
    "MX": {
        "name": "Mexico",
        "city": "Mexico City",
        "lat": 19.4326,
        "lon": -99.1332,
        "active": False,
        "language": "Spanish",
        "currency": "MXN",
        "currency_symbol": "MX$",
    },
    "IN": {
        "name": "India",
        "city": "Mumbai",
        "lat": 19.0760,
        "lon": 72.8777,
        "active": False,
        "language": "English",
        "currency": "INR",
        "currency_symbol": "₹",
    },
}

DEFAULT_COUNTRIES: list[str] = ["US", "DE", "JP", "AU", "BR"]
EXTRA_COUNTRIES: list[str] = ["GB", "SG", "MX", "IN"]
SUPPORTED_COUNTRY_CODES: list[str] = list(COUNTRY_POOL.keys())

PRESET_QUERIES: list[str] = [
    "best hatchback",
    "Chinese EVs reliability",
    "best compact phone 2026",
    "Is AI in a bubble?",
]

STAGES: list[dict[str, Any]] = [
    {
        "id": 0,
        "name": "Baseline (Local Free Fetch)",
        "description": "Single unlocalized vantage point: DuckDuckGo HTML search + direct fetches, no proxies, no JS.",
    },
    {
        "id": 1,
        "name": "Geo-Search",
        "description": "Parallel Oxylabs /v1/search per country; Qwen4 synthesizes from titles + snippets.",
    },
    {
        "id": 2,
        "name": "Deep Markdown",
        "description": "Oxylabs /v1/search + /v1/scrape (markdown) per country; raw-HTML vs clean-Markdown byte stats.",
    },
    {
        "id": 3,
        "name": "Visual Proof & Vision",
        "description": "JS-rendered screenshots + AI parsing per country; Qwen4 Vision compares the visual reality.",
    },
]


def country_meta(code: str) -> dict[str, Any]:
    """Return public metadata for a country code (raises KeyError if unknown)."""
    entry = COUNTRY_POOL[code]
    return {"code": code, **{k: v for k, v in entry.items()}}


def country_name(code: str) -> str:
    entry = COUNTRY_POOL.get(code)
    return entry["name"] if entry else code
