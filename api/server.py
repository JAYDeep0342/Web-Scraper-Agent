"""FastAPI app — Universal Web Scraper API.

Scrapes product/listing/directory data from B2B, ecommerce, CMS and
generic websites through a single public contract: POST /scrape/universal.
See api/routers/universal.py for the endpoint and api/dispatch.py for the
internal platform-classification/normalization logic it calls.

Run:
    python main.py
    # or: uvicorn api.server:app --host 0.0.0.0 --port 8000
"""

import asyncio
import logging
import sys

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("scraper-api")

# ---------------------------------------------------------------------------
# FastAPI app
# ---------------------------------------------------------------------------
app = FastAPI(
    title="Universal Web Scraper API",
    version="3.0",
    description="Scrapes structured data (products, listings, suppliers, businesses) "
                "from B2B catalogs, ecommerce sites, CMS-based sites, and generic websites.",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ---------------------------------------------------------------------------
# Routers — POST /scrape/universal is the only public scraping endpoint.
# EcommerceAgent/SocialAgent are still used internally (see api/dispatch.py's
# classify_and_dispatch) but are no longer separately routed.
# ---------------------------------------------------------------------------
from api.routers import universal
app.include_router(universal.router)


@app.get("/health")
def health():
    """Quick health check."""
    return {"status": "ok", "service": "universal-web-scraper"}


@app.on_event("startup")
async def _warm_parse_pool():
    """Pay the CPU-bound-parsing process pool's one-time spawn cost (~2s to fork
    os.cpu_count() worker processes, measured live) here at boot, not on whichever
    request happens to be first. Browser launch stays lazy on purpose (see
    BrowserManager) — it's the rare path; this pool is the common one.
    """
    import asyncio
    import os

    from agents.universal_agent import _PARSE_POOL

    loop = asyncio.get_running_loop()
    await asyncio.gather(*[loop.run_in_executor(_PARSE_POOL, sum, [1, 2, 3]) for _ in range(os.cpu_count() or 4)])
    logger.info("[STARTUP] Parse process pool warmed")
