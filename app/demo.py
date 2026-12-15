"""Demo mode: realistic simulated Oxylabs responses and Pillow-generated,
localized webpage mockups.

Demo mode lets every stage (0-3) be rehearsed and tested end-to-end — SSE
streaming, map animations, the Visual Proof Strip, the Pillow vision
downscaler and even real Qwen4 Vision synthesis — without burning a single
live Oxylabs credit. Simulated calls are counted transparently in a separate
``oxylabs_simulated_calls`` counter.
"""

from __future__ import annotations

import asyncio
import io
import random
import uuid
from typing import Any, Optional

from PIL import Image, ImageDraw, ImageFont

from .config import sanitize_payload
from .countries import country_name
from .models import (
    BlindSpot,
    ConsensusPoint,
    RegionAnalysis,
    RealityDiff,
    VisualCallout,
    VisualComparison,
    band_for_score,
)
from .oxylabs_client import (
    AI_PARSE_PROMPT,
    ApiCounter,
    ScrapeResponse,
    SearchResponse,
    SearchResult,
)


# ---------------------------------------------------------------------------
# Country flavor packs
# ---------------------------------------------------------------------------
DEMO_PACKS: dict[str, dict[str, Any]] = {
    "US": {
        "group": "en", "language": "English", "greeting": "Home",
        "nav": ["News", "Reviews", "Deals", "Videos"],
        "accent": (37, 99, 235), "bg": (246, 247, 249), "font": "dejavu",
        "currency": "USD", "symbol": "$",
        "sections": ("Overview", "Prices & Specs", "Verdict"),
        "tagline": "America's road-tested reviews",
        "layout_note": "wide three-column grid with a hero banner",
        "sites": [
            ("caranddriver.com", "Car and Driver"),
            ("electrek.co", "Electrek"),
            ("nytimes.com", "The New York Times"),
            ("thdrive.com", "The Drive"),
            ("kbb.com", "Kelley Blue Book"),
        ],
    },
    "DE": {
        "group": "de", "language": "German", "greeting": "Startseite",
        "nav": ["Nachrichten", "Tests", "Angebote", "Reisen"],
        "accent": (220, 38, 38), "bg": (247, 246, 244), "font": "dejavu",
        "currency": "EUR", "symbol": "€",
        "sections": ("Einleitung", "Preise & Fakten", "Fazit"),
        "tagline": "Präzise Tests aus Deutschland",
        "layout_note": "dense, table-heavy layout with strict typography",
        "sites": [
            ("autobild.de", "Auto Bild"),
            ("heise.de", "heise online"),
            ("sz.de", "Süddeutsche Zeitung"),
            ("motor-talk.de", "motor-talk"),
            ("stern.de", "STERN"),
        ],
    },
    "JP": {
        "group": "jp", "language": "Japanese", "greeting": "ホーム",
        "nav": ["ニュース", "レビュー", "おすすめ", "比較"],
        "accent": (190, 30, 60), "bg": (250, 249, 247), "font": "cjk",
        "currency": "JPY", "symbol": "¥",
        "sections": ("概要", "価格とスペック", "結論"),
        "tagline": "東京発、徹底レビュー",
        "layout_note": "vertical card stack with dense information blocks",
        "sites": [
            ("carview.jp", "Car View"),
            ("impress.jp", "IMPRESS"),
            ("nikkei.com", "Nikkei"),
            ("car.watch.impress.co.jp", "Car Watch"),
            ("itmedia.co.jp", "ITmedia"),
        ],
    },
    "AU": {
        "group": "en", "language": "English", "greeting": "Home",
        "nav": ["News", "Reviews", "Deals", "4WD"],
        "accent": (22, 163, 74), "bg": (245, 248, 246), "font": "dejavu",
        "currency": "AUD", "symbol": "AU$",
        "sections": ("Overview", "Prices & Specs", "Verdict"),
        "tagline": "Sun-baked, road-ready reviews",
        "layout_note": "wide banner hero with a side rail of deals",
        "sites": [
            ("drive.com.au", "drive"),
            ("news.com.au", "news.com.au"),
            ("smh.com.au", "SMH"),
            ("carsguide.com.au", "CarsGuide"),
            ("motoring.com.au", "Motoring"),
        ],
    },
    "BR": {
        "group": "pt", "language": "Portuguese", "greeting": "Início",
        "nav": ["Notícias", "Testes", "Ofertas", "Fotos"],
        "accent": (4, 120, 87), "bg": (248, 247, 243), "font": "dejavu",
        "currency": "BRL", "symbol": "R$",
        "sections": ("Introdução", "Preços e Ficha", "Veredito"),
        "tagline": "Do Brasil para o mundo, com teste",
        "layout_note": "hero carousel with bold color blocks",
        "sites": [
            ("globo.com", "G1"),
            ("uol.com.br", "UOL"),
            ("autoesporte.com.br", "AutoEsporte"),
            ("terra.com.br", "Terra"),
            ("quoto.com.br", "Quoto"),
        ],
    },
    "GB": {
        "group": "en", "language": "English", "greeting": "Home",
        "nav": ["News", "Reviews", "Deals", "Motoring"],
        "accent": (79, 70, 229), "bg": (246, 246, 249), "font": "dejavu",
        "currency": "GBP", "symbol": "£",
        "sections": ("Overview", "Prices & Specs", "Verdict"),
        "tagline": "British road tests, weekly",
        "layout_note": "classic broadsheet columns with a review index",
        "sites": [
            ("autotrader.co.uk", "Autotrader"),
            ("bbc.co.uk", "BBC News"),
            ("theguardian.com", "The Guardian"),
            ("whatcar.com", "What Car?"),
            ("evbook.co.uk", "EvBook"),
        ],
    },
    "SG": {
        "group": "en", "language": "English", "greeting": "Home",
        "nav": ["News", "Reviews", "Deals", "Motor"],
        "accent": (234, 88, 12), "bg": (248, 247, 245), "font": "dejavu",
        "currency": "SGD", "symbol": "S$",
        "sections": ("Overview", "Prices & Specs", "Verdict"),
        "tagline": "City-state motoring intelligence",
        "layout_note": "compact card grid tuned for mobile-first readers",
        "sites": [
            ("straitstimes.com", "The Straits Times"),
            ("channelnewsasia.com", "CNA"),
            ("businesstimes.com.sg", "BT"),
            ("autoworld.com.sg", "AutoWorld"),
            ("sgcarstrends.com", "SG Car Trends"),
        ],
    },
    "MX": {
        "group": "en", "language": "Spanish", "greeting": "Inicio",
        "nav": ["Noticias", "Pruebas", "Ofertas", "Video"],
        "accent": (22, 101, 52), "bg": (247, 246, 243), "font": "dejavu",
        "currency": "MXN", "symbol": "MX$",
        "sections": ("Introducción", "Precios y Ficha", "Veredicto"),
        "tagline": "Motor y tecnología, en español",
        "layout_note": "bold hero with horizontal scroll cards",
        "sites": [
            ("eluniversal.com.mx", "El Universal"),
            ("expansion.com", "Expansión"),
            ("milenio.com", "Milenio"),
            ("auto.com.mx", "Auto.mx"),
            ("motorpasion.com", "Motor Pasión"),
        ],
    },
    "IN": {
        "group": "en", "language": "English", "greeting": "Home",
        "nav": ["News", "Reviews", "Deals", "Tech"],
        "accent": (217, 119, 6), "bg": (248, 246, 242), "font": "dejavu",
        "currency": "INR", "symbol": "₹",
        "sections": ("Overview", "Prices & Specs", "Verdict"),
        "tagline": "Value-first reviews for every budget",
        "layout_note": "price-led table layout with comparison strips",
        "sites": [
            ("timesofindia.indiatimes.com", "TOI"),
            ("hindustantimes.com", "Hindustan Times"),
            ("ndtv.com", "NDTV"),
            ("zigwheels.com", "ZigWheels"),
            ("economictimes.indiatimes.com", "ET"),
        ],
    },
}

DEFAULT_PACK_CODE = "US"

# Per-country editorial architecture for the Pillow mockups — every market
# gets a visibly different page (not identical 3-box templates): grid vs
# table vs dark stack vs hero-split vs bold blocks vs broadsheet columns...
PACK_STYLE: dict[str, dict[str, Any]] = {
    "US": {"style": "grid", "dark": False, "accent2": (8, 145, 178)},
    "DE": {"style": "table", "dark": False, "accent2": (24, 24, 27)},
    "JP": {"style": "stack", "dark": True, "accent2": (244, 63, 94)},
    "AU": {"style": "hero_split", "dark": False, "accent2": (234, 179, 8)},
    "BR": {"style": "blocks", "dark": False, "accent2": (250, 204, 21)},
    "GB": {"style": "broadsheet", "dark": False, "accent2": (14, 165, 233)},
    "SG": {"style": "mobile_grid", "dark": False, "accent2": (249, 115, 22)},
    "MX": {"style": "scroll", "dark": False, "accent2": (239, 68, 68)},
    "IN": {"style": "price_table", "dark": False, "accent2": (14, 116, 144)},
}


def style_for(code: str) -> dict[str, Any]:
    return PACK_STYLE.get(code) or PACK_STYLE[DEFAULT_PACK_CODE]


_CITY_BY_CODE = {
    "US": "New York", "DE": "Berlin", "JP": "Tokyo", "AU": "Sydney", "BR": "São Paulo",
    "GB": "London", "SG": "Singapore", "MX": "Mexico City", "IN": "Mumbai",
}


def pack_for(code: str) -> dict[str, Any]:
    return DEMO_PACKS.get(code) or DEMO_PACKS[DEFAULT_PACK_CODE]





# ---------------------------------------------------------------------------
# Theme detection + fixture content
# ---------------------------------------------------------------------------
def theme_for_query(query: str) -> str:
    text = (query or "").lower()
    tokens = set(text.replace(",", " ").split())
    if "hatchback" in text or "car" in tokens:
        return "cars"
    if "ev" in tokens or "electric" in tokens or "evs" in tokens:
        return "ev"
    if "phone" in tokens or "phones" in tokens or "smartphone" in tokens:
        return "phones"
    if "ai" in tokens or "bubble" in tokens or "artificial" in tokens:
        return "ai"
    return "generic"


THEME_DATA: dict[str, dict[str, Any]] = {
    "cars": {
        "entities": ["hatchback segment", "safety kits", "hybrid drivetrains"],
        "consensus_phrase": "running costs, safety kits and city-friendly size",
        "blind_spot_phrase": "local tax incentives and hybrid-only city zones",
    },
    "ev": {
        "entities": ["Blade battery packs", "LFP chemistry", "charging networks"],
        "consensus_phrase": "real-world range deficits in winter and charging-network gaps",
        "blind_spot_phrase": "battery-recall history and used-value collapse fears",
    },
    "phones": {
        "entities": ["satellite SOS", "multi-year update promises", "camera systems"],
        "consensus_phrase": "camera consistency and multi-year update promises",
        "blind_spot_phrase": "carrier-locked variants and regional band support",
    },
    "ai": {
        "entities": ["hyperscalers", "startup burn rates", "inference costs"],
        "consensus_phrase": "capex outrunning near-term revenue",
        "blind_spot_phrase": "local sovereignty models and state-funded compute",
    },
    "generic": {
        "entities": ["major outlets", "consumer guides"],
        "consensus_phrase": "the same core facts repeating across markets",
        "blind_spot_phrase": "locally specific angles never exported abroad",
    },
}


# ---------------------------------------------------------------------------
# Region-authentic lineups — ONE source of truth shared by the rendered PNG
# mockups, the search snippets, the scraped markdown tables and the AI-parsed
# JSON, so Qwen4 Vision sees exactly what the snippets and JSON claim.
# Each entry: name (local model/label), price (local-FX display string),
# spec (badge chips), tag (one-line editorial framing).
# ---------------------------------------------------------------------------
REGIONAL_LINEUPS: dict[str, dict[str, list[dict[str, str]]]] = {
    "cars": {
        "US": [
            {"name": "Honda Civic Hatchback", "price": "$27,450",
             "spec": "4.6★|33 MPG combined|1.5L turbo",
             "tag": "The benchmark hatch that finally got fun."},
            {"name": "Mazda3 Hatchback", "price": "$25,850",
             "spec": "4.5★|32 MPG combined|2.5L NA",
             "tag": "Driver's pick — premium cabin at mainstream money."},
            {"name": "Toyota Corolla Hatchback", "price": "$24,780",
             "spec": "4.7★|34 MPG combined|hybrid available",
             "tag": "Bulletproof resale, cheapest cost-to-run in segment."},
        ],
        "DE": [
            {"name": "VW Golf 8.5", "price": "€31,200",
             "spec": "4.8★|4.9 L/100 km|eHybrid available",
             "tag": "Der Referenzkompakt — digital, aber lesbar."},
            {"name": "Skoda Scala", "price": "€25,890",
             "spec": "4.4★|4.7 L/100 km|1.0 TGI",
             "tag": "Most room per euro in the segment."},
            {"name": "Opel Astra", "price": "€29,400",
             "spec": "4.5★|5.1 L/100 km|full hybrid",
             "tag": "The fleet default that families keep."},
        ],
        "JP": [
            {"name": "Toyota Aqua", "price": "¥2,480,000",
             "spec": "4.6★|38.0 km/L|hybrid",
             "tag": "燃費の王者 — 都市部の第一台。"},
            {"name": "Honda Fit e:HEV", "price": "¥2,140,000",
             "spec": "4.7★|27.8 km/L|sport hybrid",
             "tag": "走って楽しいハイブリッドハッチ。"},
            {"name": "Suzuki Swift", "price": "¥1,727,000",
             "spec": "4.4★|24.4 km/L|mild hybrid",
             "tag": "轻量で取り回し良好 — 都市の相棒。"},
        ],
        "AU": [
            {"name": "Toyota Corolla Hatch", "price": "AU$32,110",
             "spec": "4.6★|5.1 L/100km|hybrid",
             "tag": "The resale king buyers keep coming back to."},
            {"name": "MG4 Excite EV", "price": "AU$38,990",
             "spec": "4.5★|350 km range|64 kWh",
             "tag": "The EV that made electric the default pick."},
            {"name": "Hyundai i30", "price": "AU$29,000",
             "spec": "4.4★|6.6 L/100km|1.5L",
             "tag": "Warranty-heavy value for suburban runabouts."},
        ],
        "BR": [
            {"name": "Hyundai HB20", "price": "R$ 92.990",
             "spec": "4.5★|14.2 km/l|1.0 turbo",
             "tag": "O queridinho das capitais — barato e completo."},
            {"name": "Chevrolet Onix", "price": "R$ 89.990",
             "spec": "4.4★|13.8 km/l|1.0 turbo",
             "tag": "Rede de concessionárias decide a compra."},
            {"name": "BYD Dolphin Mini", "price": "R$ 115.800",
             "spec": "4.6★|278 km range|38 kWh",
             "tag": "O elétrico urbano que invadiu as médias."},
        ],
        "GB": [
            {"name": "VW Golf eHybrid", "price": "£27,895",
             "spec": "4.7★|325 MPG|1.5 TSI hybrid",
             "tag": "The company-car default, finally fun to drive."},
            {"name": "Toyota Corolla Hatch", "price": "£26,995",
             "spec": "4.6★|58 MPG|hybrid",
             "tag": "Resale and reliability sell it locally."},
            {"name": "Skoda Fabia", "price": "£19,440",
             "spec": "4.3★|52 MPG|1.0 TSI",
             "tag": "The rational first car on every forecourt."},
        ],
        "SG": [
            {"name": "Honda Fit e:HEV", "price": "S$108,888",
             "spec": "4.6★|22 km/L|hybrid",
             "tag": "COE math still crowns the efficient runabout."},
            {"name": "Toyota Yaris Cross", "price": "S$125,888",
             "spec": "4.5★|19 km/L|hybrid AWD",
             "tag": "City SUV habit wins the family shortlist."},
            {"name": "BYD Atto 3", "price": "S$139,999",
             "spec": "4.4★|480 km range|EV",
             "tag": "EV quotas finally make electric plausible."},
        ],
        "MX": [
            {"name": "Chevrolet Onix Hatch", "price": "MX$359,900",
             "spec": "4.4★|16.8 km/l|1.0 turbo",
             "tag": "El competido rey de las calles."},
            {"name": "VW Polo Trendline", "price": "MX$379,900",
             "spec": "4.5★|15.9 km/l|1.6L",
             "tag": "Seguridad y reventa favorecen al Polo."},
            {"name": "Mazda 2", "price": "MX$399,900",
             "spec": "4.5★|16.2 km/l|2.0L",
             "tag": "Acabados premium por debajo del premium."},
        ],
        "IN": [
            {"name": "Maruti Suzuki Swift", "price": "₹6.49 L",
             "spec": "4.5★|28.4 kmpl|CNG option",
             "tag": "The default first car of every metro."},
            {"name": "Tata Altroz", "price": "₹6.99 L",
             "spec": "4.4★|5-star GNCAP|1.2L",
             "tag": "Safety scores changed the shortlist."},
            {"name": "Honda Jazz", "price": "₹8.25 L",
             "spec": "4.5★|18.7 kmpl|hybrid",
             "tag": "Magic seats still win city families."},
        ],
    },
    "ev": {
        "US": [
            {"name": "Polestar 2", "price": "$47,900",
             "spec": "4.4★|270 mi EPA|Geely-owned",
             "tag": "The Chinese-owned benchmark US reviewers trust."},
            {"name": "Volvo EX30", "price": "$34,950",
             "spec": "4.3★|228 mi EPA|Geely-owned",
             "tag": "Small, fast, and quietly Chinese-capitalled."},
            {"name": "Tesla Model 3", "price": "$42,490",
             "spec": "4.6★|272 mi EPA|benchmark",
             "tag": "Every reliability story compares against it."},
        ],
        "DE": [
            {"name": "BYD Dolphin", "price": "€29,990",
             "spec": "4.4★|449 km WLTP|Blade battery",
             "tag": "Der chinesische Preisbrecher im Test."},
            {"name": "MG4 Electric", "price": "€28,360",
             "spec": "4.3★|350 km WLTP|entry EV",
             "tag": "Price-led, but the fleet data convinces."},
            {"name": "VW ID.3", "price": "€34,990",
             "spec": "4.5★|420 km WLTP|local yardstick",
             "tag": "Heimischer Maßstab gegen den Import."},
        ],
        "JP": [
            {"name": "Nissan Sakura", "price": "¥1,991,000",
             "spec": "4.5★|311 km|kei EV",
             "tag": "Kei-car EV king of the suburbs."},
            {"name": "BYD ATTO 3", "price": "¥4,400,000",
             "spec": "4.3★|480 km|Blade battery",
             "tag": "The Chinese SUV Tokyo fleets actually buy."},
            {"name": "Honda e:Ny1", "price": "¥4,598,000",
             "spec": "4.4★|410 km|domestic habit",
             "tag": "Hybrid habit meets battery reality."},
        ],
        "AU": [
            {"name": "MG4 Essence", "price": "AU$39,990",
             "spec": "4.4★|350 km|value EV",
             "tag": "The price that dragged EVs mainstream."},
            {"name": "BYD Atto 3", "price": "AU$42,430",
             "spec": "4.4★|420 km|Blade battery",
             "tag": "Fleet sales prove the reliability story."},
            {"name": "Tesla Model Y", "price": "AU$61,900",
             "spec": "4.6★|455 km|fleet benchmark",
             "tag": "The used-market truth-teller."},
        ],
        "BR": [
            {"name": "BYD Dolphin Mini", "price": "R$ 115.800",
             "spec": "4.5★|278 km|city EV",
             "tag": "O elétrico de entrada que vende em fila."},
            {"name": "BYD Dolphin+", "price": "R$ 145.800",
             "spec": "4.4★|421 km|Blade battery",
             "tag": "Autonomia que convence o interior."},
            {"name": "GWM Haval H6 HEV", "price": "R$ 169.920",
             "spec": "4.4★|no-plug hybrid|SUV",
             "tag": "A ponte híbrida entre posto e tomada."},
        ],
        "GB": [
            {"name": "MG4 Comfort", "price": "£26,495",
             "spec": "4.4★|350 km|value EV",
             "tag": "The driveway EV every street now has."},
            {"name": "BYD Dolphin", "price": "£29,590",
             "spec": "4.3★|449 km|Blade battery",
             "tag": "Chinese value lands on UK driveways."},
            {"name": "Tesla Model 3", "price": "£41,630",
             "spec": "4.6★|374 mi WLTP|benchmark",
             "tag": "The benchmark every UK fleet watches."},
        ],
        "SG": [
            {"name": "BYD Atto 3", "price": "S$159,999",
             "spec": "4.4★|480 km|Blade battery",
             "tag": "EV quota maths favours the Chinese SUV."},
            {"name": "Hyundai Ioniq 5", "price": "S$189,999",
             "spec": "4.6★|481 km|800V",
             "tag": "800-volt charging wins the condo garage."},
            {"name": "Polestar 2", "price": "S$219,999",
             "spec": "4.4★|476 km|Geely-owned",
             "tag": "Design-led EV for the CBD crowd."},
        ],
        "MX": [
            {"name": "BYD Dolphin", "price": "MX$599,900",
             "spec": "4.4★|421 km|Blade battery",
             "tag": "El eléctrico que entró por precio."},
            {"name": "MG4 Electric", "price": "MX$639,900",
             "spec": "4.3★|350 km|entry EV",
             "tag": "Valor por peso en la ciudad."},
            {"name": "Tesla Model 3", "price": "MX$1,050,000",
             "spec": "4.6★|272 mi|benchmark",
             "tag": "El referente de confiabilidad."},
        ],
        "IN": [
            {"name": "Tata Nexon EV", "price": "₹13.74 L",
             "spec": "4.4★|446 km|domestic",
             "tag": "The homegrown EV reliability benchmark."},
            {"name": "Tata Punch EV", "price": "₹11.99 L",
             "spec": "4.3★|421 km|city EV",
             "tag": "Compact EV for traffic-first cities."},
            {"name": "MG Comet EV", "price": "₹7.29 L",
             "spec": "4.2★|236 km|micro EV",
             "tag": "The micro-EV that taught city driving."},
        ],
    },
    "phones": {
        "US": [
            {"name": "Apple iPhone 16", "price": "$799",
             "spec": "4.6★|22h video|A18",
             "tag": "The default compact flagship every carrier pushes."},
            {"name": "Samsung Galaxy S24", "price": "$799",
             "spec": "4.4★|20h video|Snapdragon 8 Gen 3",
             "tag": "The Android compact with the deepest accessory shelf."},
            {"name": "Google Pixel 8a", "price": "$499",
             "spec": "4.5★|24h video|Tensor G3",
             "tag": "Computational photography at half the money."},
        ],
        "DE": [
            {"name": "Apple iPhone 16", "price": "€969",
             "spec": "4.6★|22h video|A18",
             "tag": "Das Kompakt-Flaggschiff mit Restwert-Garantie."},
            {"name": "Samsung Galaxy S24", "price": "€799",
             "spec": "4.4★|20h video|Snapdragon 8 Gen 3",
             "tag": "Der PreisBrecher unter den Kompakten."},
            {"name": "Nothing Phone (2a)", "price": "€349",
             "spec": "4.3★|21h video|Glyph interface",
             "tag": "Design and price punch above their class."},
        ],
        "JP": [
            {"name": "Apple iPhone 16", "price": "¥124,800",
             "spec": "4.6★|22h video|A18",
             "tag": "国内で最も売れるコンパクトフッラグシップ。"},
            {"name": "Samsung Galaxy S24", "price": "¥119,800",
             "spec": "4.4★|20h video|Snapdragon 8 Gen 3",
             "tag": "Androidcompactの定番、値下がり良好。"},
            {"name": "Xiaomi 14", "price": "¥107,800",
             "spec": "4.3★|23h video|Leica optics",
             "tag": "性价比で参入したLeicaカメラ。"},
        ],
        "AU": [
            {"name": "Apple iPhone 16", "price": "AU$1,499",
             "spec": "4.6★|22h video|A18",
             "tag": "The carrier-subsidised default on every plan."},
            {"name": "Samsung Galaxy S24", "price": "AU$1,349",
             "spec": "4.4★|20h video|Snapdragon 8 Gen 3",
             "tag": "The Android compact with local band support."},
            {"name": "Google Pixel 8a", "price": "AU$749",
             "spec": "4.5★|24h video|Tensor G3",
             "tag": "Camera-first value for the road-trip crowd."},
        ],
        "BR": [
            {"name": "Apple iPhone 16", "price": "R$ 7.299",
             "spec": "4.6★|22h video|A18",
             "tag": "O compacto premium que todo mundo quer."},
            {"name": "Samsung Galaxy S24", "price": "R$ 4.899",
             "spec": "4.4★|20h video|Snapdragon 8 Gen 3",
             "tag": "O Android compacto com rede de assistência."},
            {"name": "Motorola Edge 50 Fusion", "price": "R$ 2.499",
             "spec": "4.3★|21h video|144Hz pOLED",
             "tag": "Tela grande e preço de meio de fila."},
        ],
        "GB": [
            {"name": "Apple iPhone 16", "price": "£799",
             "spec": "4.6★|22h video|A18",
             "tag": "The SIM-free default on every high street."},
            {"name": "Samsung Galaxy S24", "price": "£719",
             "spec": "4.4★|20h video|Snapdragon 8 Gen 3",
             "tag": "Contract deals tilt the shortlist Android-ward."},
            {"name": "Google Pixel 8a", "price": "£449",
             "spec": "4.5★|24h video|Tensor G3",
             "tag": "Camera value under £500, again."},
        ],
        "SG": [
            {"name": "Apple iPhone 16", "price": "S$1,399",
             "spec": "4.6★|22h video|A18",
             "tag": "The MRT-commute default flagship."},
            {"name": "Samsung Galaxy S24", "price": "S$1,199",
             "spec": "4.4★|20h video|Snapdragon 8 Gen 3",
             "tag": "Dual- SIM and local band support win."},
            {"name": "Google Pixel 8a", "price": "S$649",
             "spec": "4.5★|24h video|Tensor G3",
             "tag": "Camera-first value for students."},
        ],
        "MX": [
            {"name": "Apple iPhone 16", "price": "MX$21,999",
             "spec": "4.6★|22h video|A18",
             "tag": "El compacto premium de siempre."},
            {"name": "Samsung Galaxy S24", "price": "MX$17,999",
             "spec": "4.4★|20h video|Snapdragon 8 Gen 3",
             "tag": "Portabilidad y bandas nacionales."},
            {"name": "Motorola Edge 50 Fusion", "price": "MX$8,999",
             "spec": "4.3★|21h video|144Hz pOLED",
             "tag": "Pantalla grande, precio contenido."},
        ],
        "IN": [
            {"name": "Apple iPhone 16", "price": "₹79,900",
             "spec": "4.6★|22h video|A18",
             "tag": "The aspirational compact everyone eye's."},
            {"name": "Samsung Galaxy S24", "price": "₹74,999",
             "spec": "4.4★|20h video|Snapdragon 8 Gen 3",
             "tag": "Festive-discount king of the compacts."},
            {"name": "Google Pixel 8a", "price": "₹42,999",
             "spec": "4.5★|24h video|Tensor G3",
             "tag": "Camera flagship killer under ₹50k."},
        ],
    },
    "ai": {
        "US": [
            {"name": "US hyperscaler capex", "price": "$230B / yr",
             "spec": "spend curve|bubble signature",
             "tag": "The bull case's favourite number."},
            {"name": "Nvidia forward P/E", "price": "65×",
             "spec": "earnings priced|perfection",
             "tag": "Priced for perfection, bulls argue."},
            {"name": "Startup burn multiple", "price": "5.2×",
             "spec": "capital efficiency|falling",
             "tag": "The metric bears watch closely."},
        ],
        "DE": [
            {"name": "EU AI Act fine ceiling", "price": "€35M",
             "spec": "compliance|cost angle",
             "tag": "Regulation is the local story, not the rally."},
            {"name": "EuroHPC sovereign compute", "price": "€20B",
             "spec": "state-funded|second curve",
             "tag": "The state-built demand nobody priced."},
            {"name": "Industrial AI backlog", "price": "+38% YoY",
             "spec": "factories|killer app",
             "tag": "Machine rooms over chat windows."},
        ],
        "JP": [
            {"name": "SoftBank AI fund", "price": "$100B",
             "spec": "sovereign-adjacent|ambition",
             "tag": "The biggest cheque in the room."},
            {"name": "GPU import spend", "price": "¥1.2T",
             "spec": "compute thirst|imported",
             "tag": "Compute hunger imported by the yen."},
            {"name": "Domestic LLM startups", "price": "140+",
             "spec": "NTT, Fujitsu, Sakana|lining up",
             "tag": "Keiretsu-backed models enter the race."},
        ],
        "AU": [
            {"name": "Data-center pipeline", "price": "4.2 GW",
             "spec": "sun + land|sovereign compute",
             "tag": "Sun and dirt become the compute edge."},
            {"name": "Sovereign compute grants", "price": "AU$1.8B",
             "spec": "Canberra|funds GPUs",
             "tag": "Canberra buys its way into the stack."},
            {"name": "Mining-sector AI pilots", "price": "+64%",
             "spec": "haulage|autonomy",
             "tag": "Autonomous haulage leads real revenue."},
        ],
        "BR": [
            {"name": "BNDES AI & semicon fund", "price": "R$ 30 bi",
             "spec": "state bank|enters race",
             "tag": "O banco estatal entra na corrida."},
            {"name": "In-region cloud capex", "price": "R$ 12 bi",
             "spec": "data centers|coast",
             "tag": "Data centers follow the coast's power."},
            {"name": "Local LLM startup pool", "price": "60+",
             "spec": "Portuguese-first|models",
             "tag": "Modelos em português ganham espaço."},
        ],
        "GB": [
            {"name": "UK AI compute strategy", "price": "£2.5B",
             "spec": "state-backed|GPUs",
             "tag": "Whitehall buys its own silicon."},
            {"name": "London AI startup funding", "price": "£4.2B",
             "spec": "Europe's deepest|pool",
             "tag": "The deepest capital pool on the continent."},
            {"name": "DeepMind halo effect", "price": "+22% YoY",
             "spec": "talent|magnet",
             "tag": "Talent follows the lab names."},
        ],
        "SG": [
            {"name": "NAIS compute grants", "price": "S$780M",
             "spec": "state|research GPUs",
             "tag": "The city-state funds its own stack."},
            {"name": "Regional cloud regions", "price": "7",
             "spec": "hyperscalers|land here",
             "tag": "Every hyperscaler lands regional-first."},
            {"name": "SEA LLM startups", "price": "40+",
             "spec": "sovereign-language|models",
             "tag": "Southeast-first models find niche pull."},
        ],
        "MX": [
            {"name": "Nearshore AI ops hubs", "price": "220+",
             "spec": "US firms|staff Mexico",
             "tag": "Nearshoring pulls the ops layer south."},
            {"name": "Data-center capex", "price": "MX$45B",
             "spec": "cloud|expansion",
             "tag": "Cloud money builds along the border."},
            {"name": "Spanish-LM projects", "price": "25+",
             "spec": "LatAm|language models",
             "tag": "Spanish-first models scale regionally."},
        ],
        "IN": [
            {"name": "IndiaAI compute mission", "price": "₹10,372 Cr",
             "spec": "state mission|GPUs",
             "tag": "The state's own GPU bargain."},
            {"name": "GPU capacity added", "price": "38,000",
             "spec": "state + private|stacks",
             "tag": "Private stacks double the mission's reach."},
            {"name": "Indic-LM startups", "price": "80+",
             "spec": "Bhashini|ecosystem",
             "tag": "The Bhashini ecosystem feeds them models."},
        ],
    },
    "generic": {
        "US": [
            {"name": "Car and Driver 10Best", "price": "",
             "spec": "national frame|outlet",
             "tag": "The national verdict every US reader trusts."},
            {"name": "Kelley Blue Book", "price": "",
             "spec": "price frame|outlet",
             "tag": "The price lens US buyers argue over."},
            {"name": "Electrek verdict", "price": "",
             "spec": "tech frame|outlet",
             "tag": "The tech-angle outlet with national reach."},
        ],
        "DE": [
            {"name": "Auto Bild Test", "price": "",
             "spec": "national frame|outlet",
             "tag": "Die Testnorm jeder deutschen Redaktion."},
            {"name": "heise online", "price": "",
             "spec": "tech frame|outlet",
             "tag": "The tech lens German readers default to."},
            {"name": "Süddeutsche Zeitung", "price": "",
             "spec": "broadsheet|outlet",
             "tag": "The framing paper of the south."},
        ],
        "JP": [
            {"name": "Car View ランキング", "price": "",
             "spec": "national frame|outlet",
             "tag": "東京発の徹底評価が基準。"},
            {"name": "ITmedia", "price": "",
             "spec": "tech frame|outlet",
             "tag": "テック読者の既定の媒体。"},
            {"name": "日経", "price": "",
             "spec": "business frame|outlet",
             "tag": "経済視点で語る国内主流媒体。"},
        ],
        "AU": [
            {"name": "drive.com.au", "price": "",
             "spec": "national frame|outlet",
             "tag": "The motoring lens every state reads."},
            {"name": "news.com.au", "price": "",
             "spec": "news frame|outlet",
             "tag": "The network default for national news."},
            {"name": "CarsGuide", "price": "",
             "spec": "price frame|outlet",
             "tag": "The pricing guide suburbia trusts."},
        ],
        "BR": [
            {"name": "G1 / Globo", "price": "",
             "spec": "national frame|outlet",
             "tag": "A moldura nacional que o Brasil lê."},
            {"name": "AutoEsporte", "price": "",
             "spec": "motoring|outlet",
             "tag": "A lente automotiva das capitais."},
            {"name": "UOL", "price": "",
             "spec": "news frame|outlet",
             "tag": "O portal que ancora o debate local."},
        ],
        "GB": [
            {"name": "Autotrader", "price": "",
             "spec": "national frame|outlet",
             "tag": "The forecourt lens of the islands."},
            {"name": "BBC News", "price": "",
             "spec": "news frame|outlet",
             "tag": "The default national framing."},
            {"name": "What Car?", "price": "",
             "spec": "price frame|outlet",
             "tag": "The buyer's guide every forecourt cites."},
        ],
        "SG": [
            {"name": "The Straits Times", "price": "",
             "spec": "national frame|outlet",
             "tag": "The city-state's paper of record."},
            {"name": "CNA", "price": "",
             "spec": "news frame|outlet",
             "tag": "Regional news default for the Lion City."},
            {"name": "SG Car Trends", "price": "",
             "spec": "motoring|outlet",
             "tag": "The COE-maths niche that rules here."},
        ],
        "MX": [
            {"name": "El Universal", "price": "",
             "spec": "national frame|outlet",
             "tag": "La marco nacional de lectura."},
            {"name": "Expansión", "price": "",
             "spec": "business frame|outlet",
             "tag": "El lente económico del centro."},
            {"name": "Auto.mx", "price": "",
             "spec": "motoring|outlet",
             "tag": "El guide motor de la Ciudad de México."},
        ],
        "IN": [
            {"name": "TOI", "price": "",
             "spec": "national frame|outlet",
             "tag": "The default national frame at breakfast."},
            {"name": "NDTV", "price": "",
             "spec": "news frame|outlet",
             "tag": "The broadcast lens of the metros."},
            {"name": "ZigWheels", "price": "",
             "spec": "motoring|outlet",
             "tag": "The enthusiast guide of the subcontinent."},
        ],
    },
}


def regional_lineup(theme: str, code: str) -> list[dict[str, str]]:
    """The three region-authentic entries for a theme/country pair."""
    table = REGIONAL_LINEUPS.get(theme) or REGIONAL_LINEUPS["generic"]
    entries = table.get(code)
    if entries:
        return entries
    return table.get(DEFAULT_PACK_CODE) or []

TITLE_TEMPLATES: dict[str, dict[str, list[str]]] = {
    "cars": {
        "en": [
            "The best hatchbacks of 2026, ranked",
            "{q}: our top five picks",
            "Hatchback comparison test 2026",
            "Cheap-to-run hatchbacks that don't feel cheap",
            "Why hatchbacks are winning back buyers",
        ],
        "de": [
            "Die besten Hatchbacks 2026 im Test",
            "{q}: unsere Top fünf",
            "Hatchback-Vergleichstest 2026",
            "Günstig fahrende Hatchbacks ohne Kompromisse",
            "Warum Hatchbacks Kunden zurückgewinnen",
        ],
        "jp": [
            "2026年のベストハッチバックおすすめ",
            "{q}:徹底比較レビュー",
            "ハッチバック評価テスト 2026",
            "燃費のよいハッチバックおすすめ",
            "買い時シーズンまとめ",
        ],
        "pt": [
            "Os melhores hatchbacks de 2026",
            "{q}: nossos cinco favoritos",
            "Teste comparativo de hatchbacks 2026",
            "Hatchbacks econômicos que valem a pena",
            "Por que os hatchbacks voltaram a crescer",
        ],
    },
    "ev": {
        "en": [
            "Chinese EVs: are they actually reliable?",
            "{q}: five-year ownership report",
            "EV reliability rankings 2026",
            "Battery degradation: what owners see",
            "The used EV market tells the truth",
        ],
        "de": [
            "Chinas E-Autos: wie zuverlässig sind sie?",
            "{q}: Bericht nach fünf Jahren",
            "Zuverlässigkeits-Ranking E-Autos 2026",
            "Batteriedegradation: was Fahrer sehen",
            "Gebrauchte E-Autos enthüllen die Wahrheit",
        ],
        "jp": [
            "中国EVは本当に信頼できるか",
            "{q}:5年所有レポート",
            "EV信頼性ランキング 2026",
            "バッテリー劣化の実態",
            "中古EV市場が語る真実",
        ],
        "pt": [
            "EVs chineses: são realmente confiáveis?",
            "{q}: relatório de cinco anos",
            "Ranking de confiabilidade de EVs 2026",
            "Degradação da bateria: o que os donos veem",
            "O mercado de EVs usados diz a verdade",
        ],
    },
    "phones": {
        "en": [
            "Best compact phone 2026: the shortlist",
            "{q}: hands-on after a month",
            "Small phones aren't dead — here's why",
            "Compact flagships compared: battery life",
            "The best compact phone 2026 for every budget",
        ],
        "de": [
            "Bestes kompaktes Smartphone 2026",
            "{q}: einen Monat im Test",
            "Kleine Phones sind nicht tot",
            "Kompakte Flaggschiffe im Akkuvergleich",
            "Der beste Kompakt-Smartphone 2026 für jedes Budget",
        ],
        "jp": [
            "2026年ベストコンパクトスマホ",
            "{q}:1ヶ月使ってみた",
            "小型スマホは死んでいない",
            "コンパクトフッラグシップバッテリー比較",
            "予算別ベストコンパクトスマホ 2026",
        ],
        "pt": [
            "Melhor celular compacto 2026",
            "{q}: um mês de uso",
            "Celulares pequenos não morreram",
            "Flagships compactos: bateria comparada",
            "O melhor celular compacto 2026 por orçamento",
        ],
    },
    "ai": {
        "en": [
            "Is AI in a bubble? The case against",
            "{q}: what the numbers say",
            "AI capex vs. AI revenue: the gap",
            "Inside the funding winter nobody named",
            "Bubble or buildout? Historians weigh in",
        ],
        "de": [
            "Ist KI in einer Blase?",
            "{q}: was die Zahlen sagen",
            "KI-Capex vs. KI-Umsatz",
            "Im Funding-Winter, den niemand benennt",
            "Blase oder Aufbau? Historiker urteilen",
        ],
        "jp": [
            "AIはバブルに入っているのか",
            "{q}:数字が語る真実",
            "AI设备投资 vs 收益の隔たり",
            "名前のない资金の冬の中へ",
            "バブルか建设か、史家が语る",
        ],
        "pt": [
            "A IA está em bolha? O caso contrário",
            "{q}: o que os números dizem",
            "Capex de IA vs. receita de IA",
            "Dentro do inverno de funding",
            "Bolha ou construção? Historiadores avaliam",
        ],
    },
    "generic": {
        "en": [
            "{q}: the latest reviews",
            "Top {q} picks for 2026",
            "{q} explained in five minutes",
            "What {q} means for buyers right now",
            "{q}: expert roundup",
        ],
        "de": [
            "{q}: die aktuellen Tests",
            "Top {q} Empfehlungen 2026",
            "{q} in fünf Minuten erklärt",
            "Was {q} für Käufer bedeutet",
            "{q}: Experten-Rundblick",
        ],
        "jp": [
            "{q}:最新のレビュー",
            "2026年 おすすめ{q}",
            "{q}を5分で解説",
            "いま{q}が購買者に意味するもの",
            "{q}:専門家まとめ",
        ],
        "pt": [
            "{q}: as análises mais recentes",
            "Escolhas de {q} para 2026",
            "{q} explicado em cinco minutos",
            "O que {q} significa para compradores",
            "{q}: visão geral de especialistas",
        ],
    },
}

SNIPPET_TEMPLATES: dict[str, dict[str, list[str]]] = {
    "cars": {
        "en": [
            "Our testers ranked {n0} ({p0}), {n1} ({p1}) and {n2} ({p2}) on price, safety and running costs — {n0} leads the segment.",
            "Reliability and resale values shift the ranking; the full {price} breakdown for {n0}, {n1} and {n2} is inside.",
            "City-friendly sizing plus hybrid options make the {n0} the default first car for many families.",
        ],
        "de": [
            "Unsere Tester bewerteten {n0} ({p0}), {n1} ({p1}) und {n2} ({p2}) nach Preis, Sicherheit und laufenden Kosten — {n0} führt.",
            "Zuverlässigkeit und Wiederverkaufswert verschieben das Ranking; die {price}-Analyse zu {n0}, {n1} und {n2} steht innen.",
            "Stadtaugliche Maße plus Hybridoptionen machen den {n0} zum ersten Auto vieler Familien.",
        ],
        "jp": [
            "テスト班が{n0}({p0})、{n1}({p1})、{n2}({p2})を価格・安全性・維持費で評価 — 首位は{n0}。",
            "信頼性とリセールバリューが順位を左右;{n0}・{n1}・{n2}の{price}詳細は本編で。",
            "都会で扱いやすくハイブリッドも選べるため{n0}が家庭の第一台に。",
        ],
        "pt": [
            "Nossos testadores avaliaram {n0} ({p0}), {n1} ({p1}) e {n2} ({p2}) por preço, segurança e custo — {n0} lidera.",
            "Confiabilidade e valor de revenda mudam o ranking; a análise de {price} de {n0}, {n1} e {n2} está dentro.",
            "Tamanho urbano e opções híbridas tornam o {n0} o carro padrão de muitas famílias.",
        ],
    },
    "ev": {
        "en": [
            "Five-year fleet data shows battery loss averaging {pct}% — {n0} ({p0}) and {n1} ({p1}) lead warranty confidence.",
            "Charging coverage and software updates separate the leaders; {n2} ({p2}) opens the field.",
            "Independent teardowns reveal where cost cuts show up in the {n0} and {n1} cabins and packs.",
        ],
        "de": [
            "Fünf Jahresflottendaten zeigen einen Batterieverlust von {pct}% — {n0} ({p0}) und {n1} ({p1}) führen bei Garantie-Sicherheit.",
            "Ladenetz und Software-Updates trennen die Spitzenreiter; {n2} ({p2}) eröffnet das Feld.",
            "Unabhängige Teardowns zeigen, wo Kostensenkungen im {n0}- und {n1}-Innenraum spürbar sind.",
        ],
        "jp": [
            "5年データでバッテリー劣化は平均{pct}% — {n0}({p0})と{n1}({p1})が保証信頼で先行。",
            "充電ネットワークとソフト更新が差を生む;{n2}({p2})がエントリー。",
            "分解調査で{n0}と{n1}の车内・パックのコスト削減が明らかに。",
        ],
        "pt": [
            "Dados de frotas por cinco anos mostram perda média de {pct}% na bateria — {n0} ({p0}) e {n1} ({p1}) lideram em garantia.",
            "Cobertura de recarga e atualizações separam os líderes; {n2} ({p2}) abre o campo.",
            "Desmontagens independentes revelam onde os cortes de custo aparecem no cabin do {n0} e {n1}.",
        ],
    },
    "phones": {
        "en": [
            "We measured real-world battery, thermals and low-light camera across {n0} ({p0}), {n1} ({p1}) and {n2} ({p2}).",
            "Update promise length and repairability decide long-term value; {n0} street price near {price}.",
            "Satellite SOS, eSIM and band support vary wildly by market — check the {n2} before importing.",
        ],
        "de": [
            "Akku, Thermik und Nachtkamera von {n0} ({p0}), {n1} ({p1}) und {n2} ({p2}) im Realtest.",
            "Update-Dauer und Reparierbarkeit entscheiden; Straßenpreis der {n0} nahe {price}.",
            "Satelliten-Notruf, eSIM und Bandunterstützung variieren je Markt — {n2} vor dem Import prüfen.",
        ],
        "jp": [
            "{n0}({p0})、{n1}({p1})、{n2}({p2})を実測:バッテリー、発熱、暗所カメラ。",
            "更新承诺と修理しやすさが长期价值を决定;{n0}の実売价は{price}前后。",
            "卫星SOS、eSIM、バンド対応は市场差が大きい — {n2}は輸入前确认。",
        ],
        "pt": [
            "Medimos bateria real, térmica e câmera noturna em {n0} ({p0}), {n1} ({p1}) e {n2} ({p2}).",
            "Tempo de atualizações e reparabilidade definem o valor; preço de rua do {n0} perto de {price}.",
            "SOS via satélite, eSIM e suporte de bandas variam por mercado — confira o {n2} antes de importar.",
        ],
    },
    "ai": {
        "en": [
            "Capex guidance rose {pct}% year-over-year while inference revenue lags — {n0}: {p0}.",
            "Founders argue this buildout is railroads, not dot-coms; {n1} ({p1}) is the bull case.",
            "Sovereign compute adds a second, state-funded demand curve — {n2}: {p2}.",
        ],
        "de": [
            "Capex-Prognosen stiegen um {pct}% im Jahresvergleich, Inferenz-Umsätze hinterherhinken — {n0}: {p0}.",
            "Gründer sehen Eisenbahnen, nicht Dot-coms; {n1} ({p1}) ist das Bull-Case-Argument.",
            "Souveräne Compute-Programme ergänzen eine zweite Nachfragekurve — {n2}: {p2}.",
        ],
        "jp": [
            "设备投资指南は前年比{pct}%増、推论収益は遅れる — {n0}:{p0}。",
            "创业者は铁路建设说とドットコム说を论じる;{n1}({p1})が强気サイドの根拠。",
            "主权コンピュートが2本目の需要曲线を加える — {n2}:{p2}。",
        ],
        "pt": [
            "O capex orientado subiu {pct}% em um ano enquanto a receita de inferência atrasa — {n0}: {p0}.",
            "Fundadores argumentam ferrovias, não bolha pontocom; {n1} ({p1}) é o caso otimista.",
            "Computação soberana adiciona uma segunda curva estatal — {n2}: {p2}.",
        ],
    },
    "generic": {
        "en": [
            "Coverage concentrates on {topic}; most outlets lead with {n0}.",
            "Local angles diverge quickly once pricing and regulation enter the story — see {n1}.",
            "Early reporting is thin; treat {n2} numbers as provisional until official data lands.",
        ],
        "de": [
            "Die Berichterstattung konzentriert sich auf {topic}; viele Redaktionen {n0} zuerst anführen.",
            "Lokale Winkel divergieren schnell, sobald Preise und Regularien ins Spiel kommen — siehe {n1}.",
            "Frühe Meldungen sind dünn; Zahlen von {n2} vor offiziellen Daten vorläufig behandeln.",
        ],
        "jp": [
            "报道は{topic}に集中;多くの媒体が{n0}を前列に置く。",
            "価格と规制が入ると、现地视点がすぐに分かれる — {n1}を参照。",
            "初期报道は薄く、{n2}の数字は公式数据まで暂定的とみなす。",
        ],
        "pt": [
            "A cobertura se concentra em {topic}; a maioria dos veículos começa com {n0}.",
            "Ângulos locais divergem rápido quando preços e regulação entram — veja {n1}.",
            "Reportagem inicial é fraca; trate números de {n2} como provisórios.",
        ],
    },
}


_TOPIC_WORDS = {
    "cars": "price-to-performance ratios and safety equipment",
    "ev": "battery warranties and charging access",
    "phones": "camera systems and update policies",
    "ai": "compute spending and monetization timelines",
    "generic": "the primary sources and verified facts",
}


def _group_for(code: str) -> str:
    return pack_for(code).get("group", "en")


def _rng_for(*parts: str) -> random.Random:
    return random.Random("|".join(parts))


# ---------------------------------------------------------------------------
# Simulated Oxylabs responses
# ---------------------------------------------------------------------------
def _lineup_fmt(theme: str, country: str, query: str, rng: random.Random) -> dict[str, Any]:
    """Format placeholders shared by every snippet template: the exact
    region-authentic names/prices from the rendered mockups."""
    lineup = regional_lineup(theme, country)
    fmt: dict[str, Any] = {
        "q": query,
        "pct": rng.randint(3, 19),
        "n": rng.randint(4, 9),
        "topic": _TOPIC_WORDS[theme],
    }
    for slot in range(3):
        entry = lineup[slot] if slot < len(lineup) else {}
        name = entry.get("name", "the segment")
        price = entry.get("price") or ""
        fmt[f"n{slot}"] = name
        fmt[f"p{slot}"] = price
    fmt["price"] = fmt.get("p0") or fmt.get("p1") or fmt.get("p2") or ""
    return fmt


def demo_search_response(query: str, country: str, *, max_results: int = 5) -> SearchResponse:
    rng = _rng_for("search", query, country)
    pack = pack_for(country)
    theme = theme_for_query(query)
    titles = TITLE_TEMPLATES[theme][_group_for(country)]
    snippets = SNIPPET_TEMPLATES[theme][_group_for(country)]
    results: list[SearchResult] = []
    count = max(1, min(int(max_results), len(pack["sites"])))
    for index in range(count):
        domain, _site = pack["sites"][index % len(pack["sites"])]
        title = titles[index % len(titles)].format(q=query)
        snippet = rng.choice(snippets).format(**_lineup_fmt(theme, country, query, rng))
        slug = "-".join(word for word in query.lower().split() if word)[:40] or "topic"
        results.append(
            SearchResult(
                title=title,
                url=f"https://{domain}/{slug}-{index + 1}",
                position=index + 1,
                snippet=snippet,
            )
        )
    return SearchResponse(
        query=query,
        location=country,
        results=results,
        request_id=f"demo-search-{uuid.uuid4().hex[:12]}",
        state="done",
        http_status=200,
        latency_ms=rng.randint(180, 900),
        demo=True,
        request_payload=sanitize_payload(
            {"query": query, "max_results": count, "location": country}
        ),
    )


def demo_scrape_markdown(url: str, country: str, query: str) -> ScrapeResponse:
    rng = _rng_for("scrape", query, country, url)
    pack = pack_for(country)
    theme = theme_for_query(query)
    data = THEME_DATA[theme]
    titles = TITLE_TEMPLATES[theme][_group_for(country)]
    title = rng.choice(titles).format(q=query)
    sections = pack["sections"]
    city = _CITY_BY_CODE.get(country, "the capital")
    price_rows = []
    for entry in regional_lineup(theme, country):
        price = entry.get("price") or "—"
        spec = (entry.get("spec") or "").replace("|", " · ")
        price_rows.append(f"| {entry['name']} | {price} | {spec} |")
    markdown = "\n".join(
        [
            f"# {title}",
            "",
            f"**{pack['sites'][0][1]}** · {city}, {country} · {pack['language']} coverage",
            "",
            f"## {sections[0]}",
            "",
            f"Coverage of \"{query}\" in {country_name(country)} leads with {data['consensus_phrase']}. "
            f"Our newsroom in {city} tracked {rng.randint(4, 12)} primary sources this week; the framing "
            f"differs noticeably from neighboring markets on {data['blind_spot_phrase']}.",
            "",
            f"## {sections[1]}",
            "",
            "| Model / Item | Price | Key spec |",
            "|---|---|---|",
            *price_rows,
            "",
            f"Prices shown in {pack['currency']} as reported locally; conversions omitted on purpose.",
            "",
            f"## {sections[2]}",
            "",
            f"Bottom line for {country} readers: the segment rewards patience — wait for the facelift "
            "cycle, compare insurance bundles, and watch the local incentive calendar before committing.",
            "",
        ]
    )
    return ScrapeResponse(
        requested_url=url,
        url=url,
        location=country,
        markdown=markdown,
        request_id=f"demo-scrape-{uuid.uuid4().hex[:12]}",
        http_status=200,
        latency_ms=rng.randint(400, 1600),
        demo=True,
        request_payload=sanitize_payload(
            {"url": url, "location": country, "output": ["markdown"]}
        ),
    )


def demo_ai_json(query: str, country: str, url: str) -> dict[str, Any]:
    rng = _rng_for("aijson", query, country, url)
    pack = pack_for(country)
    theme = theme_for_query(query)
    data = THEME_DATA[theme]
    titles = TITLE_TEMPLATES[theme][_group_for(country)]
    title = rng.choice(titles).format(q=query)
    sentiment = rng.choice(["positive", "mixed", "skeptical", "negative"])
    lineup = regional_lineup(theme, country)
    prices = [
        f"{entry['name']}: {entry['price']}" for entry in lineup if entry.get("price")
    ]
    names = [entry["name"] for entry in lineup]
    return {
        "headline": title,
        "core_claim": (
            f"Coverage of '{query}' frames {data['consensus_phrase']} as decisive "
            f"for {country_name(country)} readers."
        ),
        "sentiment": sentiment,
        "prices_or_specs": prices,
        "primary_entities": names + list(data["entities"][:1]),
        "language": pack["language"],
        "layout_style": style_for(country)["style"],
    }


# ---------------------------------------------------------------------------
# Stage 0 baseline simulation (single local vantage point)
# ---------------------------------------------------------------------------
def build_demo_baseline(query: str) -> dict[str, Any]:
    rng = _rng_for("baseline", query)
    results = [
        {
            "title": f"{query.title()} — the US headline take",
            "url": "https://html.duckduckgo.test/result-1",
            "snippet": f"English-language, US-centric coverage of '{query}' with national framing.",
        },
        {
            "title": f"Latest on {query}",
            "url": "https://www.reuters.test/world/latest",
            "snippet": "Wire-service summary; global angles only where they affect US readers.",
        },
        {
            "title": f"{query}: what it means locally",
            "url": "https://localnews.test/story",
            "snippet": "Single-market perspective; regional pricing and language variants absent.",
        },
        {
            "title": f"Discussion: {query}",
            "url": "https://forum.test/threads/1",
            "snippet": "Community thread; heavily US-commentary dominated.",
        },
        {
            "title": f"{query} resources",
            "url": "https://wiki.test/wiki/query",
            "snippet": "Aggregated links; stale and unlocalized.",
        },
    ]
    fetches = [
        {
            "url": r["url"],
            "status": 200,
            "bytes": rng.randint(40_000, 180_000),
            "blocked": False,
            "js_shell": False,
            "error": None,
        }
        for r in results[:2]
    ]
    fetches.append({"url": results[2]["url"], "status": 403, "bytes": 1_240, "blocked": True, "js_shell": False, "error": None})
    fetches.append({"url": results[3]["url"], "status": 429, "bytes": 890, "blocked": True, "js_shell": False, "error": None})
    fetches.append({"url": results[4]["url"], "status": 200, "bytes": 1_900, "blocked": False, "js_shell": True, "error": None})
    return {
        "status": 200,
        "results": results,
        "fetches": fetches,
        "captcha": False,
        "bytes": 48_213,
        "demo": True,
    }


# ---------------------------------------------------------------------------
# Pillow-generated localized webpage mockups (Stage 3 demo screenshots)
# ---------------------------------------------------------------------------
_FONT_CACHE: dict[tuple[str, int], Any] = {}

_FONT_PATHS = {
    "dejavu": "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "dejavu_bold": "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "cjk": "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "cjk_bold": "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
}


def _font(kind: str, size: int, bold: bool = False) -> Any:
    cache_key = (f"{kind}{'_bold' if bold else ''}", size)
    if cache_key in _FONT_CACHE:
        return _FONT_CACHE[cache_key]
    font: Any = None
    path = _FONT_PATHS.get(cache_key[0])
    if path:
        try:
            font = ImageFont.truetype(path, size)
        except OSError:
            font = None
    if font is None:
        try:
            font = ImageFont.load_default(size=size)
        except TypeError:  # pragma: no cover - very old Pillow
            font = ImageFont.load_default()
    _FONT_CACHE[cache_key] = font
    return font


def _wrap_text(draw: ImageDraw.ImageDraw, text: str, font: Any, max_width: int) -> list[str]:
    words = (text or "").split()
    if not words:
        return [""]
    lines: list[str] = []
    current = words[0]
    for word in words[1:]:
        candidate = f"{current} {word}"
        if draw.textlength(candidate, font=font) <= max_width:
            current = candidate
        else:
            lines.append(current)
            current = word
    lines.append(current)
    return lines


def _lerp_color(a: tuple, b: tuple, t: float) -> tuple:
    return tuple(int(a[c] + (b[c] - a[c]) * t) for c in range(3))


def _gradient_panel(draw: ImageDraw.ImageDraw, box: list, c1: tuple, c2: tuple) -> None:
    x0, y0, x1, y1 = [int(v) for v in box]
    span = max(1, y1 - y0)
    for row in range(span):
        draw.line([(x0, y0 + row), (x1, y0 + row)], fill=_lerp_color(c1, c2, row / span))


def _vector_icon(
    draw: ImageDraw.ImageDraw, kind: str, box: list,
    primary: tuple, secondary: tuple, ink: tuple,
) -> None:
    """Clean stylized geometric product artwork (no photos, no gradients-of-nothing)."""
    x0, y0, x1, y1 = [int(v) for v in box]
    w = max(1, x1 - x0)
    h = max(1, y1 - y0)
    if kind == "cars":
        draw.rounded_rectangle(
            [x0 + 0.10 * w, y0 + 0.46 * h, x1 - 0.10 * w, y0 + 0.74 * h],
            radius=int(0.07 * h), fill=primary,
        )
        draw.polygon(
            [(x0 + 0.30 * w, y0 + 0.48 * h), (x0 + 0.40 * w, y0 + 0.24 * h),
             (x0 + 0.64 * w, y0 + 0.24 * h), (x0 + 0.74 * w, y0 + 0.48 * h)],
            fill=secondary,
        )
        draw.polygon(
            [(x0 + 0.35 * w, y0 + 0.45 * h), (x0 + 0.43 * w, y0 + 0.29 * h),
             (x0 + 0.61 * w, y0 + 0.29 * h), (x0 + 0.69 * w, y0 + 0.45 * h)],
            fill=_lerp_color(secondary, (255, 255, 255), 0.6),
        )
        r = 0.085 * w
        for wx in (x0 + 0.28 * w, x0 + 0.72 * w):
            draw.ellipse([wx - r, y0 + 0.74 * h - r, wx + r, y0 + 0.74 * h + r], fill=(15, 20, 30))
            hr = r * 0.45
            draw.ellipse([wx - hr, y0 + 0.74 * h - hr, wx + hr, y0 + 0.74 * h + hr], fill=(148, 163, 184))
        draw.ellipse([x1 - 0.17 * w, y0 + 0.52 * h, x1 - 0.12 * w, y0 + 0.58 * h], fill=(255, 255, 255))
    elif kind == "ev":
        draw.rounded_rectangle(
            [x0 + 0.20 * w, y0 + 0.30 * h, x0 + 0.76 * w, y0 + 0.82 * h],
            radius=int(0.05 * h), outline=primary, width=max(3, int(0.02 * w)),
        )
        draw.rectangle([x0 + 0.76 * w, y0 + 0.46 * h, x0 + 0.83 * w, y0 + 0.66 * h], fill=primary)
        for i in range(3):
            bx = x0 + 0.26 * w + i * 0.16 * w
            fill = secondary if i < 2 else _lerp_color(secondary, (255, 255, 255), 0.65)
            draw.rectangle([bx, y0 + 0.38 * h, bx + 0.10 * w, y0 + 0.74 * h], fill=fill)
        draw.polygon(
            [(x0 + 0.52 * w, y0 + 0.06 * h), (x0 + 0.38 * w, y0 + 0.38 * h),
             (x0 + 0.47 * w, y0 + 0.38 * h), (x0 + 0.41 * w, y0 + 0.60 * h),
             (x0 + 0.58 * w, y0 + 0.30 * h), (x0 + 0.49 * w, y0 + 0.30 * h)],
            fill=(250, 204, 21),
        )
    elif kind == "phones":
        draw.rounded_rectangle(
            [x0 + 0.38 * w, y0 + 0.08 * h, x0 + 0.62 * w, y0 + 0.92 * h],
            radius=int(0.06 * h), fill=secondary, outline=primary, width=max(3, int(0.015 * w)),
        )
        draw.rectangle(
            [x0 + 0.415 * w, y0 + 0.15 * h, x0 + 0.585 * w, y0 + 0.82 * h],
            fill=_lerp_color(primary, (255, 255, 255), 0.8),
        )
        draw.rectangle([x0 + 0.46 * w, y0 + 0.11 * h, x0 + 0.54 * w, y0 + 0.135 * h], fill=(15, 20, 30))
        for dx in (0.44, 0.50):
            draw.ellipse(
                [x0 + dx * w, y0 + 0.66 * h, x0 + (dx + 0.05) * w, y0 + 0.72 * h],
                fill=primary,
            )
    else:  # ai / generic: node graph
        nodes = [(0.28, 0.30), (0.72, 0.26), (0.50, 0.54), (0.24, 0.74), (0.76, 0.70)]
        pts = [(x0 + fx * w, y0 + fy * h) for fx, fy in nodes]
        for a, b in ((0, 2), (1, 2), (2, 3), (2, 4), (0, 1)):
            draw.line([pts[a], pts[b]], fill=secondary, width=max(2, int(0.012 * w)))
        for i, (px, py) in enumerate(pts):
            r = 0.055 * w if i == 2 else 0.035 * w
            draw.ellipse([px - r, py - r, px + r, py + r], fill=primary if i == 2 else secondary)
            draw.ellipse([px - r * 0.4, py - r * 0.4, px + r * 0.4, py + r * 0.4], fill=ink)


def _chip(
    draw: ImageDraw.ImageDraw, x: int, y: int, text: str, font: Any,
    fg: tuple, bg: tuple, pad_x: int = 12,
) -> int:
    tw = int(draw.textlength(text, font=font))
    th = getattr(font, "size", 16) or 16
    h = th + 12
    draw.rounded_rectangle([x, y, x + tw + 2 * pad_x, y + h], radius=h // 2, fill=bg)
    draw.text((x + pad_x, y + 5), text, font=font, fill=fg)
    return tw + 2 * pad_x


def _spec_chips(
    draw: ImageDraw.ImageDraw, x: int, y: int, spec: str, font: Any,
    accent: tuple, card_bg: tuple, max_width: int,
) -> int:
    """Render `A|B|C` spec strings as badge chips (rating / MPG / kWh ...)."""
    cursor = x
    for part in [p for p in (spec or "").split("|") if p.strip()]:
        part = part.strip()
        is_rating = "★" in part
        bg = (254, 243, 199) if is_rating else card_bg
        fg = (180, 83, 9) if is_rating else accent
        used = cursor - x
        if used + len(part) * 12 + 40 > max_width:
            break
        cursor += _chip(draw, cursor, y, part, font, fg, bg) + 8
    return cursor


def _card_tint(accent: tuple, accent2: tuple, tint: int) -> tuple:
    """Rotate three artwork palettes so the cards in one market never look
    like identical clones to Qwen4 Vision."""
    base = (51, 65, 85)
    primaries = [accent, accent2, base]
    secondaries = [accent2, accent, accent]
    return primaries[tint % 3], secondaries[tint % 3]


def _entry_block(
    draw: ImageDraw.ImageDraw, entry: dict, box: list, theme: str,
    accent: tuple, accent2: tuple, ink: tuple, sub: tuple,
    card_bg: tuple, hair: tuple, font_kind: str, icon_on_panel: bool,
    tint: int = 0,
) -> None:
    """Illustration panel + name + local-FX price + spec badges + tagline."""
    x0, y0, x1, y1 = [int(v) for v in box]
    w = x1 - x0
    h = y1 - y0
    pad = max(10, int(h * 0.045))
    ih = int(h * 0.44)
    ip, isec = _card_tint(accent, accent2, tint)
    if icon_on_panel:
        panel_c1 = _lerp_color(ip, (255, 255, 255), 0.82)
        panel_c2 = _lerp_color(ip, (255, 255, 255), 0.45)
        iink = ink
    else:
        panel_c1 = _lerp_color(ip, (10, 14, 22), 0.55)
        panel_c2 = (12, 16, 26)
        iink = (240, 244, 250)
    _gradient_panel(draw, [x0 + pad, y0 + pad, x1 - pad, y0 + pad + ih], panel_c1, panel_c2)
    _vector_icon(draw, theme, [x0 + pad, y0 + pad, x1 - pad, y0 + pad + ih], ip, isec, iink)
    ty = y0 + pad + ih + int(h * 0.03)
    name_font = _font(font_kind, max(18, int(h * 0.052)), bold=True)
    for line in _wrap_text(draw, entry["name"], name_font, w - 2 * pad)[:2]:
        draw.text((x0 + pad, ty), line, font=name_font, fill=ink)
        ty += int(h * 0.062)
    if entry.get("price"):
        draw.text(
            (x0 + pad, ty + int(h * 0.008)), entry["price"],
            font=_font(font_kind, max(18, int(h * 0.056)), bold=True), fill=accent,
        )
        ty += int(h * 0.075)
    chip_font = _font(font_kind, max(13, int(h * 0.036)))
    _spec_chips(draw, x0 + pad, ty, entry.get("spec", ""), chip_font,
                _lerp_color(accent, (120, 130, 150), 0.5), card_bg, w - 2 * pad)
    ty += max(13, int(h * 0.036)) + 20
    tag_font = _font(font_kind, max(14, int(h * 0.038)))
    for line in _wrap_text(draw, entry.get("tag", ""), tag_font, w - 2 * pad)[:2]:
        draw.text((x0 + pad, ty), line, font=tag_font, fill=sub)
        ty += int(h * 0.048)


def _render_layout(
    draw: ImageDraw.ImageDraw, style: str, dark: bool, box: list, lineup: list,
    theme: str, accent: tuple, accent2: tuple, ink: tuple, sub: tuple,
    card_bg: tuple, hair: tuple, font_kind: str,
) -> None:
    x0, y0, x1, y1 = [int(v) for v in box]
    w = x1 - x0
    h = y1 - y0
    gap = 26
    icon_on_panel = not dark

    if style in ("grid", "hero_split"):
        top = y0
        if style == "hero_split":
            hero_h = int(h * 0.34)
            _gradient_panel(draw, [x0, y0, x1, y0 + hero_h], accent, _lerp_color(accent, (0, 0, 0), 0.45))
            _vector_icon(draw, theme, [x0 + w - 340, y0 + 12, x1 - 24, y0 + hero_h - 12],
                         (255, 255, 255), _lerp_color(accent2, (255, 255, 255), 0.5), (255, 255, 255))
            priced = any(entry.get("price") for entry in lineup)
            hf = _font(font_kind, 34, bold=True)
            if priced:
                draw.text((x0 + 28, y0 + 34), "Sun-baked, road-ready picks", font=hf, fill=(255, 255, 255))
                draw.text((x0 + 28, y0 + 84), "Every panel here is priced in local dollars — no conversions.",
                          font=_font(font_kind, 22), fill=(226, 240, 232))
            else:
                draw.text((x0 + 28, y0 + 34), "The local angle, straight from Sydney", font=hf, fill=(255, 255, 255))
                draw.text((x0 + 28, y0 + 84), "Numbers and stakes only this market sees — no imported framing.",
                          font=_font(font_kind, 22), fill=(226, 240, 232))
            top = y0 + hero_h + 24
        cw = (w - 2 * gap) // 3
        ch = y1 - top
        for i, entry in enumerate(lineup):
            cx = x0 + i * (cw + gap)
            draw.rounded_rectangle([cx, top, cx + cw, y1], radius=16, fill=card_bg, outline=hair, width=2)
            _entry_block(draw, entry, [cx, top, cx + cw, y1], theme, accent, accent2,
                         ink, sub, card_bg, hair, font_kind, icon_on_panel, tint=i)

    elif style == "table":
        left_w = int(w * 0.40)
        draw.text((x0, y0), "TESTERGEBNIS", font=_font(font_kind, 20, bold=True), fill=accent)
        draw.rectangle([x0, y0 + 30, x0 + 84, y0 + 34], fill=accent)
        if theme in ("cars", "ev", "phones"):
            standfirst = (
                "Drei Modelle, fünf Jahre Flottendaten: wir zeigen, wo Preis, "
                "Sicherheit und laufende Kosten wirklich zusammenkommen — ohne "
                "Konversionen, in Euro wie vor Ort."
            )
        else:
            standfirst = (
                "Regulierung, staatliche Compute-Programme und die lokale "
                "Industrie: die deutsche Lesart der Frage — in Euro gedacht, "
                "ohne importierte Rahmung."
            )
        ty = y0 + 56
        for line in _wrap_text(draw, standfirst, _font(font_kind, 24), left_w - 20):
            draw.text((x0, ty), line, font=_font(font_kind, 24), fill=ink)
            ty += 34
        tx = x0 + left_w + 40
        tw = x1 - tx
        draw.rectangle([tx, y0, x1, y1], outline=hair, width=2)
        draw.rectangle([tx, y0, x1, y0 + 52], fill=(24, 24, 27))
        col1 = tx + 20
        col2 = tx + int(tw * 0.52)
        col3 = tx + int(tw * 0.78)
        head_font = _font(font_kind, 20, bold=True)
        priced = any(entry.get("price") for entry in lineup)
        h1, h2, h3 = ("MODELL", "PREIS", "NOTEN") if priced else ("THEMA", "KENNZAHL", "WINKEL")
        draw.text((col1, y0 + 14), h1, font=head_font, fill=(255, 255, 255))
        draw.text((col2, y0 + 14), h2, font=head_font, fill=(255, 255, 255))
        draw.text((col3, y0 + 14), h3, font=head_font, fill=(255, 255, 255))
        row_h = (y1 - y0 - 52) // max(1, len(lineup))
        name_font = _font(font_kind, 24, bold=True)
        body_font = _font(font_kind, 20)
        for i, entry in enumerate(lineup):
            ry = y0 + 52 + i * row_h
            if i:
                draw.line([(tx, ry), (x1, ry)], fill=hair, width=1)
            draw.text((col1, ry + int(row_h * 0.22)), entry["name"], font=name_font, fill=ink)
            draw.text((col2, ry + int(row_h * 0.22)), entry.get("price", "—"),
                      font=_font(font_kind, 24, bold=True), fill=accent)
            rating = (entry.get("spec", "").split("|") or ["—"])[0]
            draw.text((col3, ry + int(row_h * 0.22)), rating, font=body_font, fill=(180, 83, 9))

    elif style == "stack":
        ch = (h - 2 * gap) // 3
        for i, entry in enumerate(lineup):
            cy = y0 + i * (ch + gap)
            draw.rounded_rectangle([x0, cy, x1, cy + ch], radius=14, fill=card_bg, outline=hair, width=2)
            draw.rectangle([x0, cy, x0 + 6, cy + ch], fill=accent)
            thumb = int(ch * 0.78)
            ip, isec = _card_tint(accent, accent2, i)
            _gradient_panel(draw, [x0 + 18, cy + 14, x0 + 18 + thumb, cy + ch - 14],
                            _lerp_color(ip, (10, 14, 22), 0.6), (12, 16, 26))
            _vector_icon(draw, theme, [x0 + 18, cy + 14, x0 + 18 + thumb, cy + ch - 14],
                         _lerp_color(ip, (255, 255, 255), 0.4), isec, (240, 244, 250))
            tx = x0 + thumb + 44
            ty = cy + 16
            draw.text((tx, ty), entry["name"], font=_font(font_kind, 28, bold=True), fill=ink)
            ty += 40
            draw.text((tx, ty), entry.get("price", ""), font=_font(font_kind, 26, bold=True), fill=accent)
            ty += 42
            _spec_chips(draw, tx, ty, entry.get("spec", ""), _font(font_kind, 17),
                        (148, 163, 184), card_bg, x1 - tx - 20)
            draw.text((tx, cy + ch - 44), entry.get("tag", ""), font=_font(font_kind, 20), fill=sub)

    elif style == "blocks":
        cw = (w - 2 * gap) // 3
        colors = [accent, (250, 204, 21), (37, 99, 235)]
        for i, entry in enumerate(lineup):
            cx = x0 + i * (cw + gap)
            fill = colors[i % 3]
            fg = (255, 255, 255) if i != 1 else (30, 41, 59)
            draw.rectangle([cx, y0, cx + cw, y1], fill=fill)
            draw.rectangle([cx, y0, cx + cw, y0 + 8], fill=(255, 255, 255))
            _vector_icon(draw, theme, [cx + cw - 210, y0 + 16, cx + cw - 20, y0 + 200],
                         fg, _lerp_color(fill, (255, 255, 255), 0.55), fg)
            draw.text((cx + 22, y0 + 30), f"0{i + 1}", font=_font(font_kind, 26, bold=True),
                      fill=_lerp_color(fill, (255, 255, 255), 0.5))
            ty = y0 + 230
            for line in _wrap_text(draw, entry["name"], _font(font_kind, 30, bold=True), cw - 44)[:2]:
                draw.text((cx + 22, ty), line, font=_font(font_kind, 30, bold=True), fill=fg)
                ty += 38
            draw.text((cx + 22, ty + 6), entry.get("price", ""),
                      font=_font(font_kind, 32, bold=True), fill=fg)
            ty += 60
            for line in _wrap_text(draw, entry.get("tag", ""), _font(font_kind, 21), cw - 44)[:2]:
                draw.text((cx + 22, ty), line, font=_font(font_kind, 21),
                          fill=_lerp_color(fill, fg, 0.85))
                ty += 28
        for i in range(3):
            dx = (w - 3 * 14) // 2 + i * 22
            draw.ellipse([dx, y1 - 26, dx + 10, y1 - 16],
                         fill=accent if i == 0 else hair)

    elif style == "broadsheet":
        cw = (w - 2 * 36) // 3
        for i, entry in enumerate(lineup):
            cx = x0 + i * (cw + 36)
            if i:
                draw.line([(cx - 18, y0), (cx - 18, y1)], fill=hair, width=1)
            ty = y0
            draw.text((cx, ty), entry["name"], font=_font(font_kind, 27, bold=True), fill=ink)
            ty += 38
            draw.rectangle([cx, ty, cx + cw, ty + 3], fill=accent)
            ty += 18
            draw.text((cx, ty), entry.get("price", ""), font=_font(font_kind, 26, bold=True), fill=accent)
            ty += 44
            for part in [p for p in (entry.get("spec", "").split("|")) if p.strip()]:
                draw.text((cx, ty), "· " + part.strip(), font=_font(font_kind, 19), fill=sub)
                ty += 28
            ty += 10
            for line in _wrap_text(draw, entry.get("tag", ""), _font(font_kind, 20), cw)[:4]:
                draw.text((cx, ty), line, font=_font(font_kind, 20), fill=ink)
                ty += 27

    elif style == "mobile_grid":
        cw = (w - gap) // 2
        ch = (h - gap) // 2
        for i, entry in enumerate(lineup):
            cx = x0 + (i % 2) * (cw + gap)
            cy = y0 + (i // 2) * (ch + gap)
            draw.rounded_rectangle([cx, cy, cx + cw, cy + ch], radius=18, fill=card_bg, outline=hair, width=2)
            _entry_block(draw, entry, [cx, cy, cx + cw, cy + ch], theme, accent, accent2,
                         ink, sub, card_bg, hair, font_kind, icon_on_panel, tint=i)
        cx = x0 + (2 % 2) * (cw + gap)
        cy = y0 + (2 // 2) * (ch + gap)
        draw.rounded_rectangle([cx, cy, cx + cw, cy + ch], radius=18, outline=accent, width=2)
        draw.text((cx + 24, cy + ch // 2 - 16), "+ more local picks →",
                  font=_font(font_kind, 26, bold=True), fill=accent)

    elif style == "scroll":
        cw = int(w * 0.46)
        for i, entry in enumerate(lineup):
            cx = x0 + i * (cw - 30)
            if cx > x1:
                break
            draw.rounded_rectangle([cx, y0, cx + cw, y1], radius=16, fill=card_bg, outline=hair, width=2)
            _entry_block(draw, entry, [cx, y0, cx + cw, y1], theme, accent, accent2,
                         ink, sub, card_bg, hair, font_kind, icon_on_panel, tint=i)
        draw.rounded_rectangle([x0, y1 - 14, x1, y1 - 6], radius=4, fill=hair)
        draw.rounded_rectangle([x0, y1 - 14, x0 + int(w * 0.55), y1 - 6], radius=4, fill=accent)

    elif style == "price_table":  # IN
        draw.text((x0, y0), "PRICE-LED COMPARISON", font=_font(font_kind, 20, bold=True), fill=accent)
        row_h = (h - 40) // max(1, len(lineup))
        bar_max = int(w * 0.34)
        for i, entry in enumerate(lineup):
            ry = y0 + 40 + i * row_h
            draw.line([(x0, ry), (x1, ry)], fill=hair, width=1)
            draw.text((x0, ry + int(row_h * 0.3)), entry["name"],
                      font=_font(font_kind, 25, bold=True), fill=ink)
            draw.text((x0 + int(w * 0.42), ry + int(row_h * 0.28)), entry.get("price", "—"),
                      font=_font(font_kind, 26, bold=True), fill=accent)
            bw = int(bar_max * (1 - i * 0.22))
            draw.rectangle([x0 + int(w * 0.66), ry + int(row_h * 0.32),
                            x0 + int(w * 0.66) + bw, ry + int(row_h * 0.32) + 14], fill=accent2)
            rating = (entry.get("spec", "").split("|") or [""])[0]
            if rating:
                draw.text((x0 + int(w * 0.66) + bw + 14, ry + int(row_h * 0.24)), rating,
                          font=_font(font_kind, 19), fill=(180, 83, 9))

    else:  # unknown style → fall back to grid
        _render_layout(draw, "grid", dark, box, lineup, theme, accent, accent2,
                       ink, sub, card_bg, hair, font_kind)


def generate_mock_screenshot(
    query: str, country: str, *, url: str = "", width: int = 1600, height: int = 1000
) -> bytes:
    """Render a crisp, high-resolution localized webpage mockup PNG.

    Every market gets its own editorial architecture (grid / data-table /
    dark card stack / hero-split / bold blocks / broadsheet / mobile grid /
    scroll row / price table), localized navbar + wordmark, region-authentic
    product lineups with real local-FX prices, geometric vector artwork and
    spec/rating badges — so Qwen4 Vision compares genuinely distinct local
    realities, not one shared template.
    """
    rng = _rng_for("shot", query, country)
    pack = pack_for(country)
    theme = theme_for_query(query)
    titles = TITLE_TEMPLATES[theme][_group_for(country)]
    lineup = regional_lineup(theme, country)
    style = style_for(country)
    st = style["style"]
    dark = bool(style["dark"])
    accent = pack["accent"]
    accent2 = style["accent2"]

    bg = (11, 15, 24) if dark else pack["bg"]
    ink = (240, 244, 250) if dark else (17, 24, 39)
    sub = (148, 163, 184) if dark else (107, 114, 128)
    card_bg = (19, 26, 39) if dark else (255, 255, 255)
    hair = (44, 55, 74) if dark else (226, 230, 236)
    header_bg = (8, 12, 20) if dark else (255, 255, 255)
    font_kind = pack.get("font", "dejavu")

    image = Image.new("RGB", (width, height), bg)
    draw = ImageDraw.Draw(image)

    # Localized top chrome: accent bar, wordmark, nav, site label
    draw.rectangle([0, 0, width, 8], fill=accent)
    draw.rectangle([0, 8, width, 92], fill=header_bg)
    draw.line([(0, 92), (width, 92)], fill=hair, width=2)
    draw.text((40, 28), pack["greeting"], font=_font(font_kind, 30, bold=True), fill=ink)
    nav_x = 320
    nav_font = _font(font_kind, 21)
    for item in pack["nav"]:
        draw.text((nav_x, 40), item, font=nav_font, fill=sub)
        nav_x += int(draw.textlength(item, font=nav_font)) + 40
    site_label = pack["sites"][0][1]
    site_width = draw.textlength(site_label, font=nav_font)
    draw.text((width - 40 - site_width, 40), site_label, font=nav_font, fill=accent)

    # Hero headline + localized standfirst
    headline = rng.choice(titles).format(q=query)
    hero_font = _font(font_kind, 44, bold=True)
    lines = _wrap_text(draw, headline, hero_font, width - 380)
    y = 120
    for line in lines[:2]:
        draw.text((56, y), line, font=hero_font, fill=ink)
        y += 54
    city = _CITY_BY_CODE.get(country, "")
    draw.text(
        (56, y + 4), f"{pack['tagline']} · {city} · {pack['language']}",
        font=_font(font_kind, 22), fill=sub,
    )
    y += 46
    draw.rectangle([56, y, width - 56, y + 3], fill=accent)
    y += 28

    footer_y = height - 84
    _render_layout(
        draw, st, dark, [56, y, width - 56, footer_y - 26], lineup, theme,
        accent, accent2, ink, sub, card_bg, hair, font_kind,
    )

    # Footer
    draw.rectangle([0, footer_y, width, height], fill=(8, 12, 20) if dark else (17, 24, 39))
    draw.text(
        (56, footer_y + 28),
        f"© 2026 {site_label} — {pack['language']} · {url or 'demo.local'}",
        font=_font(font_kind, 20), fill=(148, 163, 184),
    )

    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()


# ---------------------------------------------------------------------------
# Demo provider (same interface as OxylabsClient)
# ---------------------------------------------------------------------------
class DemoOxylabsProvider:
    """Stand-in for :class:`OxylabsClient` in demo mode.

    Same public interface, fixture data, short staggered latencies so SSE
    streaming and map animations shine live, and a simulated-call counter
    tracked separately from real calls.
    """

    def __init__(self, counter: ApiCounter, query: str = "") -> None:
        self.counter = counter
        self.query = query

    async def search(self, query: str, *, location: Optional[str] = None, max_results: int = 5) -> SearchResponse:
        self.counter.record_simulated()
        await asyncio.sleep(random.uniform(0.08, 0.28))
        response = demo_search_response(query, location or "US", max_results=max_results)
        response.latency_ms = random.randint(120, 480)
        return response

    async def scrape_markdown(self, url: str, *, location: Optional[str] = None) -> ScrapeResponse:
        self.counter.record_simulated()
        await asyncio.sleep(random.uniform(0.12, 0.38))
        response = demo_scrape_markdown(url, location or "US", self.query)
        response.latency_ms = random.randint(200, 700)
        return response

    async def scrape_visual(self, url: str, *, location: Optional[str] = None) -> ScrapeResponse:
        self.counter.record_simulated()
        await asyncio.sleep(random.uniform(0.25, 0.6))  # JS rendering feels slower
        country = location or "US"
        png = generate_mock_screenshot(self.query, country, url=url)
        return ScrapeResponse(
            requested_url=url,
            url=url,
            location=country,
            markdown="",
            screenshot_bytes=png,
            ai_json=demo_ai_json(self.query, country, url),
            request_id=f"demo-visual-{uuid.uuid4().hex[:12]}",
            http_status=200,
            latency_ms=random.randint(400, 1_100),
            demo=True,
            request_payload=sanitize_payload(
                {
                    "url": url,
                    "location": country,
                    "run_js": True,
                    "device": "desktop",
                    "output": ["screenshot", "json"],
                    "json": {"prompt": AI_PARSE_PROMPT},
                }
            ),
        )


# ---------------------------------------------------------------------------
# Deterministic mock synthesis (demo mode + LLM-unreachable fallback)
# ---------------------------------------------------------------------------
def build_mock_synthesis(
    *,
    stage: int,
    query: str,
    regions: list[dict[str, Any]],
    failed_regions: Optional[list[str]] = None,
    extra: Optional[dict[str, Any]] = None,
) -> RealityDiff:
    """Deterministic fixture-based synthesis used in demo mode and whenever
    the live LLM is unreachable (graceful degradation, never a hard fail)."""
    failed_regions = failed_regions or []
    extra = extra or {}
    real_regions = [r for r in regions if r.get("code") != "LOCAL"]
    codes = [r["code"] for r in real_regions]
    rng = _rng_for("mock", str(stage), query, ",".join(codes) or "local")
    theme = theme_for_query(query)
    data = THEME_DATA[theme]
    warnings: list[str] = []

    per_region: list[RegionAnalysis] = []
    for region in regions:
        code = region.get("code", "??")
        if code == "LOCAL":
            results = region.get("results") or []
            per_region.append(
                RegionAnalysis(
                    country_code="LOCAL",
                    country_name="Local (unlocalized vantage point)",
                    sentiment="mixed",
                    headline_framing=results[0]["title"] if results else f"Local view of '{query}'",
                    translated_takeaways=[
                        "Only English-language, nationally-framed coverage is reachable.",
                        "Regional prices, currencies and languages are invisible from here.",
                        "Some sources return 403/429 bot-blocks or empty JS shells.",
                    ],
                    key_entities=list(data["entities"][:2]),
                    prices_or_specs=[],
                    ai_parsed_fields={},
                    sources=[{"url": r.get("url", ""), "title": r.get("title", "")} for r in results[:3]],
                )
            )
            continue
        results = region.get("results") or []
        title = results[0]["title"] if results else f"{query} coverage"
        sentiment = rng.choice(["positive", "mixed", "skeptical", "negative"])
        lineup = regional_lineup(theme, code)
        prices = [
            f"{entry['name']}: {entry['price']}" for entry in lineup if entry.get("price")
        ]
        ai_parsed = region.get("ai_parsed") if isinstance(region.get("ai_parsed"), dict) else {}
        per_region.append(
            RegionAnalysis(
                country_code=code,
                country_name=region.get("name") or country_name(code),
                sentiment=sentiment,
                headline_framing=title,
                translated_takeaways=_mock_takeaways(theme, query, code, rng),
                key_entities=[entry["name"] for entry in lineup] or list(data["entities"]),
                prices_or_specs=prices,
                ai_parsed_fields=ai_parsed,
                sources=[{"url": r.get("url", ""), "title": r.get("title", "")} for r in results[:3]],
            )
        )

    consensus: list[ConsensusPoint] = []
    if len(codes) >= 3:
        evidence: list[str] = []
        for region in real_regions:
            results = region.get("results") or []
            if results:
                evidence.append(results[0].get("url", ""))
        consensus.append(
            ConsensusPoint(
                point=f"Coverage of '{query}' across {len(codes)} regions converges on {data['consensus_phrase']}.",
                supporting_regions=list(codes),
                evidence_urls=[u for u in evidence[:5] if u],
            )
        )
        consensus.append(
            ConsensusPoint(
                point="Every market leads with price/value framing rather than brand loyalty.",
                supporting_regions=list(codes),
                evidence_urls=[u for u in evidence[:3] if u],
            )
        )

    blind_spots: list[BlindSpot] = []
    if real_regions:
        picks = rng.sample(real_regions, k=min(2, len(real_regions)))
        for region in picks:
            code = region["code"]
            results = region.get("results") or []
            blind_spots.append(
                BlindSpot(
                    point=f"{country_name(code)} coverage uniquely emphasizes {data['blind_spot_phrase']}.",
                    regions=[code],
                    why_it_matters=(
                        "Readers outside this market miss this angle entirely — a classic "
                        "single-vantage-point blind spot that geo-distributed collection exposes."
                    ),
                    source_urls=[r.get("url", "") for r in results[:2] if r.get("url")],
                )
            )

    if stage == 0:
        score = rng.randint(66, 85)
        summary = (
            f"Baseline check: a single unlocalized vantage point reaches only part of the '{query}' "
            "conversation — regional pricing, currency, language and blocked sources stay invisible "
            "without geo-distributed collection."
        )
        warnings.append(
            "stage 0 baseline: divergence reflects reachability gaps from one viewpoint, not multi-region coverage"
        )
    else:
        score = rng.randint(28, 82)
        band_phrase = {
            "consensus": "show strong worldwide consensus",
            "regional_shift": "show meaningful regional shifts",
            "major_split": "reveal a major split in framing and facts",
        }[band_for_score(score)]
        summary = (
            f"Across {len(codes)} regions, '{query}' coverage {band_phrase}: "
            f"{data['consensus_phrase']} stays constant while local stakes diverge."
        )
    if failed_regions:
        warnings.append(f"regions with no data: {', '.join(failed_regions)}")
        summary += f" Note: {', '.join(failed_regions)} returned no usable data this run."

    visual = None
    if stage == 3 and real_regions:
        callouts = []
        for region in real_regions:
            code = region["code"]
            pack = pack_for(code)
            lineup = regional_lineup(theme, code)
            callouts.append(
                VisualCallout(
                    country_code=code,
                    layout=f"{style_for(code)['style'].replace('_', ' ')} layout, {pack['layout_note']}",
                    imagery=(
                        f"Geometric {theme} vector artwork on a {pack['language']} market palette "
                        f"with localized {style_for(code)['style']} architecture"
                    ),
                    brands_products=", ".join(entry["name"] for entry in lineup),
                    pricing_currency=f"Prices rendered in {pack['currency']} ({pack['symbol']}), unconverted",
                    localization=f"Page fully localized: {pack['language']}",
                    tone=rng.choice(["assertive", "measured", "promotional", "cautious"]),
                )
            )
        visual = VisualComparison(
            overall=(
                "Every market renders its own page architecture, navbar language, currency and "
                "region-authentic product lineup — visual proof that each country receives a "
                "genuinely customized reality, not one global template."
            ),
            per_region=callouts,
        )

    return RealityDiff(
        divergence_score=score,
        divergence_band=band_for_score(score),
        executive_summary=summary,
        global_consensus=consensus,
        regional_blind_spots=blind_spots,
        per_region=per_region,
        visual_comparison=visual,
        warnings=warnings,
    )


def _mock_takeaways(theme: str, query: str, code: str, rng: random.Random) -> list[str]:
    data = THEME_DATA[theme]
    lineup = regional_lineup(theme, code)
    priced = [entry for entry in lineup if entry.get("price")]
    price = priced[0]["price"] if priced else "local pricing"
    group = _group_for(code)
    if group == "de":
        return [
            f"Preise ab {price} — {data['consensus_phrase']} stehen im Fokus.",
            f"Lokaler Aspekt: {data['blind_spot_phrase']}.",
        ]
    if group == "jp":
        return [
            f"{price}から — {data['consensus_phrase']}が焦点。",
            f"現地视点: {data['blind_spot_phrase']}。",
        ]
    if group == "pt":
        return [
            f"Preços a partir de {price} — {data['consensus_phrase']} em foco.",
            f"Ângulo local: {data['blind_spot_phrase']}.",
        ]
    return [
        f"Prices from {price} — {data['consensus_phrase']} dominate the framing.",
        f"Local angle: {data['blind_spot_phrase']}.",
    ]
