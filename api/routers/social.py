import time
import logging
from typing import Optional
from fastapi import APIRouter, HTTPException, Query, Body
from pydantic import BaseModel, Field

from agents.social_agent import SocialAgent
from browser.browser_manager import BrowserManager

logger = logging.getLogger("social-api")

router = APIRouter(tags=["Social Media Scraper"])


class SocialRequest(BaseModel):
    url: str = Field(..., description="Social media profile URL (e.g., Instagram, Twitter)")


class SocialResponse(BaseModel):
    success: bool
    time_seconds: float
    data: dict


async def _do_scrape_social(url: str) -> SocialResponse:
    logger.info(f"[Social] Scraping URL: {url}")
    start = time.time()

    try:
        async with BrowserManager() as manager:
            agent = SocialAgent(manager)
            data = await agent.scrape(url)
    except Exception as exc:
        elapsed = round(time.time() - start, 2)
        logger.error(f"[Social] Failed after {elapsed}s: {exc}", exc_info=True)
        raise HTTPException(
            status_code=500,
            detail={
                "success": False,
                "error": "Social media scraping failed",
                "detail": str(exc),
            },
        )

    elapsed = round(time.time() - start, 2)
    logger.info(f"[Social] Scrape done in {elapsed}s for {url}")

    return SocialResponse(success=True, time_seconds=elapsed, data=data)


@router.post("/api/social/scrape", response_model=SocialResponse)
@router.post("/scrape/social", response_model=SocialResponse)
async def scrape_social_post(
    req: Optional[SocialRequest] = Body(None),
    url: Optional[str] = Query(None, description="Target social media profile URL"),
):
    """Scrapes a given social media profile URL via POST (/api/social/scrape or /scrape/social)."""
    target_url = req.url if req and req.url else url
    if not target_url:
        raise HTTPException(status_code=400, detail="Missing 'url' parameter in request body or query string.")
    return await _do_scrape_social(target_url)


@router.get("/api/social/scrape", response_model=SocialResponse)
@router.get("/scrape/social", response_model=SocialResponse)
async def scrape_social_get(url: str = Query(..., description="Target social media profile URL")):
    """Scrapes a given social media profile URL via GET (/api/social/scrape or /scrape/social)."""
    return await _do_scrape_social(url)
