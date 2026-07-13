import time
import logging
from typing import Optional
from fastapi import APIRouter, HTTPException, Query, Body

from api.dispatch import ScrapeRequest, ScrapeResponse, classify_and_dispatch, normalize_item
from browser.browser_manager import BrowserManager
from utils import metrics

logger = logging.getLogger("scrape-api")

router = APIRouter(tags=["General Scraper"])


async def _do_scrape(url: str, limit: int) -> ScrapeResponse:
    start = time.time()
    m = metrics.start()
    logger.info(f"[SCRAPE] Request received for: {url} (limit={limit})")

    async with BrowserManager() as manager:
        try:
            platform, site_type, raw_data = await classify_and_dispatch(manager, url, limit)
        except Exception as e:
            logger.error(f"[SCRAPE] Error scraping {url}: {e}", exc_info=True)
            raise HTTPException(status_code=500, detail=str(e))

        if platform == "social":
            data = raw_data
            count = 1 if data else 0
        else:
            items = raw_data if isinstance(raw_data, list) else ([raw_data] if raw_data else [])
            # Schema choice keyed on content (site_type), not which agent ran —
            # see api/routers/universal.py for why.
            schema = "b2b" if site_type == "b2b" else "ecommerce"
            data = [normalize_item(d, platform=schema) for d in items if isinstance(d, dict)]
            count = len(data)
            # images/pdf_url aren't in the b2b response shape — read the
            # pre-normalization raw output for these counters either way.
            m.incr("valid_count", sum(1 for d in data if d.get("product_name")))
            m.incr("images_found", sum(len(d.get("images") or ([d["image"]] if d.get("image") else [])) for d in items if isinstance(d, dict)))
            m.incr("pdfs_found", sum(1 for d in items if isinstance(d, dict) and d.get("pdf_url")))

    elapsed = round(time.time() - start, 2)
    logger.info(f"[SCRAPE] Done in {elapsed}s for {url} ({count} items, platform={platform}, site_type={site_type})")
    metrics.log(url)

    return ScrapeResponse(
        success=True,
        time_seconds=elapsed,
        platform=platform,
        site_type=site_type,
        count=count,
        data=data,
    )


@router.post("/api/scrape", response_model=ScrapeResponse)
@router.post("/scrape", response_model=ScrapeResponse)
async def scrape_post(
    req: Optional[ScrapeRequest] = Body(None),
    url: Optional[str] = Query(None, description="Target URL — listing/category page or a single detail page"),
    limit: int = Query(20, ge=1, le=100_000, description="Max items to scrape if it's a listing page"),
):
    """Scrape any URL via POST (/api/scrape or /scrape) — auto-detects ecommerce / social / generic B2B-CMS."""
    target_url = req.url if req and req.url else url
    target_limit = req.limit if req and req.url else limit
    if not target_url:
        raise HTTPException(status_code=400, detail="Missing 'url' parameter in request body or query string.")
    return await _do_scrape(target_url, target_limit)


@router.get("/api/scrape", response_model=ScrapeResponse)
@router.get("/scrape", response_model=ScrapeResponse)
async def scrape_get(
    url: str = Query(..., description="Target URL — listing/category page or a single detail page"),
    limit: int = Query(20, ge=1, le=100_000, description="Max items to scrape if it's a listing page"),
):
    """Scrape any URL via GET (/api/scrape or /scrape) — auto-detects ecommerce / social / generic B2B-CMS."""
    return await _do_scrape(url, limit)
