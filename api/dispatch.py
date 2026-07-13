"""Internal dispatch/normalization engine behind the one public scraping
endpoint (POST /scrape/universal). Not a router — nothing in here is mounted
directly; api/routers/universal.py is the only public surface that calls it.

Moved here verbatim from the old api/routers/scrape.py as part of the sprint-2
API consolidation — logic unchanged, just no longer double-exposed as its own
public route alongside /scrape/ecommerce and /scrape/social.
"""

import re
import logging
from pydantic import BaseModel, Field

from agents.universal_agent import UniversalAgent
from agents.ecommerce_agent import EcommerceAgent
from agents.social_agent import SocialAgent
from browser.browser_manager import BrowserManager

logger = logging.getLogger("scrape-dispatch")

_ECOMMERCE_HOSTS = re.compile(r"amazon\.|myntra\.|meesho\.|nykaa\.|snapdeal\.|bigbasket\.")
# Flipkart deliberately NOT in _ECOMMERCE_HOSTS — verified live (sprint 3):
# Flipkart search-result pages carry real server-rendered JSON-LD product
# data, so UniversalAgent's HTTP-first pipeline handles it directly: 9.96s,
# 10/10 real products, zero browser launches. Routing it through the
# always-browser EcommerceAgent instead measured 350.79s for the same
# 10-product request — over 35x slower for identical output. The other hosts
# here haven't been verified HTTP-friendly the same way, so they stay on the
# browser-based path rather than being moved on assumption.
_SOCIAL_HOSTS = re.compile(r"instagram\.com|facebook\.com|twitter\.com|x\.com|linkedin\.com")


async def classify_and_dispatch(manager: BrowserManager, url: str, limit: int) -> tuple[str, str, list | dict]:
    """Decide which agent handles `url`, run it, and return (platform, site_type, raw_data).

    `platform` is the coarse dispatch bucket (ecommerce | social | b2b).
    `site_type` is a best-effort finer label for the response — derived from what the
    agent itself already knows (SiteDetector's CMS detection, or whether the URL resolved
    straight to a product page vs a listing). It intentionally does NOT claim to distinguish
    directory / supplier_catalog / manufacturer_catalog yet — that needs real content-signal
    work, not a guess, so those stay as future refinement rather than fabricated labels.
    """
    url_lower = url.lower()

    if _ECOMMERCE_HOSTS.search(url_lower):
        agent = EcommerceAgent(manager)
        data = await agent.scrape(url, limit=limit)
        return "ecommerce", "ecommerce", data

    if _SOCIAL_HOSTS.search(url_lower):
        agent = SocialAgent(manager)
        data = await agent.scrape(url)
        return "social", "social", data

    agent = UniversalAgent(manager)
    data = await agent.scrape(url, limit=limit)
    site_type = "generic_listing" if isinstance(data, list) and len(data) != 1 else "generic_detail"
    if any(isinstance(d, dict) and d.get("specifications") for d in (data if isinstance(data, list) else [data])):
        site_type = "b2b" if site_type == "generic_listing" else "generic_detail"
    return "b2b", site_type, data


def normalize_item(raw: dict, platform: str = "b2b") -> dict:
    """Map any agent's raw item dict onto a response schema.

    Sprint-4 (Task 12) trimmed the schema to a B2B-specific field allowlist
    (brand/model/reference_no/sku/gst/specifications) — right for Eleczo-style
    catalog data, wrong forced onto consumer ecommerce results, which don't
    have those fields populated but do have images/rating/reviews that were
    being dropped. Two shapes now, chosen by `platform`:
      - "b2b"       -> the sprint-4 trimmed schema (unchanged)
      - "ecommerce" -> the fuller consumer-product schema (images, rating,
                       reviews, documents/pdf_url restored)
    Every agent still computes everything internally regardless of which
    shape is requested — this is response-shaping only, never invents values.
    """
    images = raw.get("images") or ([raw["image"]] if raw.get("image") else [])
    image = raw.get("image") or (images[0] if images else None)
    price = raw.get("price_with_tax") or raw.get("price") or raw.get("base_price")
    product_name = raw.get("product_name") or raw.get("title") or raw.get("name")

    if platform == "ecommerce":
        documents = raw.get("documents") or ([{"url": raw["pdf_url"], "type": "pdf", "label": None}] if raw.get("pdf_url") else [])
        return {
            "url": raw.get("url"),
            "product_name": product_name,
            "brand": raw.get("brand"),
            "price": price,
            "base_price": raw.get("base_price"),
            "currency": raw.get("currency"),
            "image": image,
            "images": images,
            "description": raw.get("description"),
            "category": raw.get("category"),
            "rating": raw.get("rating"),
            "reviews": raw.get("reviews"),
            "documents": documents,
        }

    return {
        "url": raw.get("url"),
        "product_name": product_name,
        "brand": raw.get("brand"),
        "model": raw.get("model"),
        "reference_no": raw.get("reference_no"),
        "sku": raw.get("sku"),
        "price": price,
        "base_price": raw.get("base_price"),
        "price_with_tax": raw.get("price_with_tax"),
        "gst": raw.get("gst"),
        "currency": raw.get("currency"),
        "image": image,
        "description": raw.get("description"),
        "specifications": raw.get("specifications") or {},
    }


class ScrapeRequest(BaseModel):
    url: str = Field(..., description="Target URL — listing/category page or a single detail page")
    limit: int = Field(default=20, ge=1, le=100_000, description="Max items to scrape if it's a listing page")


class ScrapeResponse(BaseModel):
    success: bool
    time_seconds: float
    platform: str
    site_type: str
    count: int
    data: list[dict] | dict
