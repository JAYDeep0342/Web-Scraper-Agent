"""The one public scraping endpoint — POST /scrape/universal.

Sprint-2 API consolidation: every supported site (ecommerce, social, B2B/CMS,
directory, manufacturer) goes through this single route. /scrape,
/scrape/ecommerce and /scrape/social no longer exist as separate public
routes — classify_and_dispatch() in api/dispatch.py still routes internally
to EcommerceAgent/SocialAgent/UniversalAgent exactly as before, so no
scraping capability was removed, only the public surface was collapsed to one
contract.
"""
import logging
import time

from fastapi import APIRouter, HTTPException

from api.dispatch import ScrapeRequest, ScrapeResponse, classify_and_dispatch, normalize_item
from browser.browser_manager import BrowserManager
from utils import metrics

logger = logging.getLogger("universal-api")

router = APIRouter(prefix="/scrape/universal", tags=["Universal Scraper"])


@router.post("", response_model=ScrapeResponse)
async def scrape_universal(req: ScrapeRequest):
    """Scrape any supported URL — auto-detects ecommerce / social / generic B2B-CMS
    and extracts accordingly. This is the only public scraping endpoint."""
    start = time.time()
    m = metrics.start()
    logger.info(f"[SCRAPE] Request received for: {req.url} (limit={req.limit})")

    async with BrowserManager() as manager:
        try:
            platform, site_type, raw_data = await classify_and_dispatch(manager, req.url, req.limit)
        except Exception as e:
            logger.error(f"[SCRAPE] Error scraping {req.url}: {e}", exc_info=True)
            raise HTTPException(status_code=500, detail=str(e))

        if platform == "social":
            # Profile data has a different natural shape — pass through rather than
            # forcing it into the product/listing schema.
            data = raw_data
            count = 1 if data else 0
        else:
            items = raw_data if isinstance(raw_data, list) else ([raw_data] if raw_data else [])
            # Schema choice keyed on content (site_type), not which agent ran
            # the request — Flipkart routes through UniversalAgent (platform=
            # "b2b" as a dispatch bucket) but is genuine consumer-product data,
            # not B2B catalog data, so it belongs in the ecommerce shape.
            # site_type is only "b2b" when the agent actually found real
            # specifications on the page.
            schema = "b2b" if site_type == "b2b" else "ecommerce"
            data = [normalize_item(d, platform=schema) for d in items if isinstance(d, dict)]
            count = len(data)
            # images/pdf_url aren't in the b2b response shape — these
            # observability counters read the pre-normalization raw agent
            # output instead, so they stay accurate for either shape.
            m.incr("valid_count", sum(1 for d in data if d.get("product_name")))
            m.incr("images_found", sum(len(d.get("images") or ([d["image"]] if d.get("image") else [])) for d in items if isinstance(d, dict)))
            m.incr("pdfs_found", sum(1 for d in items if isinstance(d, dict) and d.get("pdf_url")))

    elapsed = round(time.time() - start, 2)
    logger.info(f"[SCRAPE] Done in {elapsed}s for {req.url} ({count} items, platform={platform}, site_type={site_type})")
    metrics.log(req.url)

    return ScrapeResponse(
        success=True,
        time_seconds=elapsed,
        platform=platform,
        site_type=site_type,
        count=count,
        data=data,
    )
