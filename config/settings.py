# settings for Playwright agent
"""Central configuration for the universal web scraper."""

import os

# ---------------------------------------------------------------------------
# Browser
# ---------------------------------------------------------------------------
HEADLESS = os.environ.get("SCRAPER_HEADLESS", "1") == "1"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
VIEWPORT = {"width": 1366, "height": 850}
LOCALE = "en-US"

# Default navigation timeout (ms)
NAV_TIMEOUT_MS = 45_000

# ---------------------------------------------------------------------------
# Universal / E-commerce product & listing scraping
# ---------------------------------------------------------------------------
# Detail/product pages to process in parallel (tabs per browser context)
UNIVERSAL_DETAIL_CONCURRENCY = 10
ECOMMERCE_DETAIL_CONCURRENCY = 6

# Max scroll/pagination attempts before giving up on a listing feed
MAX_LISTING_SCROLLS = 40
# Consecutive scrolls with no new links found before we stop
LISTING_STALE_ROUNDS = 3

# Max plain-HTTP pagination page fetches during HTTP-first discovery before giving
# up and accepting whatever was found (each is a ~1s GET, not a browser navigation,
# so this can be generous without materially affecting wall-clock time).
MAX_HTTP_DISCOVERY_PAGES = 6

# Minimum validity score (see UniversalAgent's per-page scoring) for a page to be
# accepted as a real product/detail item rather than rejected as a category/hub/
# challenge/error page. Starting value from live testing, not a formal sweep yet.
DETAIL_PAGE_VALIDITY_THRESHOLD = 2

# How far the streaming discovery producer over-discovers beyond `limit`, to absorb
# links that fail validity/extraction without under-shooting the requested count.
# discovery_budget = limit + max(DISCOVERY_OVERSHOOT_MIN, limit * DISCOVERY_OVERSHOOT_RATIO)
DISCOVERY_OVERSHOOT_RATIO = 0.25
DISCOVERY_OVERSHOOT_MIN = 3

# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------
OUTPUT_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "outputs")
