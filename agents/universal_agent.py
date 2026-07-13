"""B2B Electrical Component Scraper Agent."""

import asyncio
import logging
import os
import time
from concurrent.futures import ProcessPoolExecutor
from playwright.async_api import BrowserContext, Page
from browser.browser_manager import BrowserManager
from browser.page_pool import PagePool
from config import settings
from utils.site_detector import SiteDetector
from utils import metrics, http_client
from agents import http_discovery, http_extractor
from discovery.engine import discover as engine_discover
from resilience.domain_cache import default_cache as domain_cache
from resilience.adaptive_concurrency import recommended_browser_concurrency

logger = logging.getLogger("b2b-agent")

# HTML parsing (BeautifulSoup/lxml) is genuinely CPU-bound (~800ms-1.2s on a real
# ~900KB product page, measured live) — not I/O, so it doesn't belong on the
# asyncio event loop. A ThreadPoolExecutor was tried first and made things WORSE
# (33-43s vs 20s wall-clock on the same benchmark) because Python threads still
# share the GIL: parsing many pages "concurrently" in threads just adds
# dispatch/context-switch overhead with no real parallelism. A process pool sidesteps
# the GIL entirely — measured live: 10 real product pages went from 12.5s
# sequential to 5.4s across 4 worker processes, a genuine ~2.3x speedup matching
# this machine's core count. Module-level and lazy (workers spawn on first use,
# then stay warm for the process's lifetime) so the ~5s cold-spawn cost is paid
# once per server process, not once per request.
_PARSE_POOL = ProcessPoolExecutor(max_workers=max(1, os.cpu_count() or 4))

# Failure reasons where a browser navigating the same URL would see the exact
# same server response — no amount of JS execution changes a 404/410. Paying a
# ~10s browser launch to re-request a resource that doesn't exist is pure waste.
_NO_BROWSER_CAN_FIX = {"http_404", "http_410"}


async def _settle(page: Page, timeout: int = 2500) -> None:
    """Wait for network activity to quiet down, capped at `timeout` ms.

    Faster than a blind sleep on quick-loading pages, and no worse than one
    on slow/tracker-heavy pages since it's bounded by the same timeout.
    """
    try:
        await page.wait_for_load_state("networkidle", timeout=timeout)
    except Exception:
        pass


class UniversalAgent:
    """Agent to universally extract products from B2B and E-commerce websites."""

    def __init__(self, browser_manager: BrowserManager):
        self.browser_manager = browser_manager

    async def scrape(self, url: str, limit: int = 10) -> list[dict]:
        """Scrape a list of products from a category or search URL.

        HTTP-first discovery: the seed page is fetched once over plain HTTP and
        mined for product links (platform-specific selectors + JSON-LD ItemList +
        a generic anchor heuristic). Playwright never opens for discovery unless
        that mining comes back empty — most B2B/Magento/WooCommerce/Shopify
        category pages are server-rendered, so the browser is the exception, not
        the rule (verified live: Eleczo's category grid needs zero JS execution).

        Streaming pipeline: discovery pushes links onto a bounded queue as soon as
        each finds them; a fixed pool of extraction workers consumes concurrently,
        so extraction overlaps discovery instead of waiting for it to finish. Stops
        as soon as `limit` valid results are collected — no further scrolling,
        pagination, or navigation.
        """
        results: list[dict] = []
        results_lock = asyncio.Lock()
        stop_event = asyncio.Event()
        num_workers = settings.UNIVERSAL_DETAIL_CONCURRENCY
        queue: asyncio.Queue = asyncio.Queue(maxsize=num_workers * 3)
        seen: set[str] = set()
        discovery_budget = limit + max(
            settings.DISCOVERY_OVERSHOOT_MIN,
            int(limit * settings.DISCOVERY_OVERSHOOT_RATIO),
        )

        # Browser is opened lazily — only the first time HTTP-first discovery or
        # per-product extraction genuinely can't do the job. A request where HTTP
        # handles everything (the common case) never launches Chromium at all.
        #
        # Adaptive, SEPARATE concurrency for browser work — sprint-2 finding:
        # reusing the same num_workers=10 HTTP-tuned concurrency for actual
        # Chromium navigation caused 10 concurrent tabs to fight over 4 CPU
        # cores (siemens.com: 70.5s, industrybuying.com: 50.0s, both 2.5-3.5x
        # over the 20s JS-heavy target). HTTP fetches stay fully concurrent
        # across all num_workers; only the browser-navigation portion is
        # additionally gated to a CPU/RAM-sized budget.
        browser_ctx: BrowserContext | None = None
        browser_ctx_lock = asyncio.Lock()
        page_pool: PagePool | None = None
        browser_concurrency = recommended_browser_concurrency()
        browser_semaphore = asyncio.Semaphore(browser_concurrency)
        metrics.incr("browser_concurrency_limit", browser_concurrency)

        async def get_browser_context() -> BrowserContext:
            nonlocal browser_ctx, page_pool
            async with browser_ctx_lock:
                if browser_ctx is None:
                    browser_ctx = await self.browser_manager.new_context(block_resources=True)
                    # Reusable page pool — measured live: context.new_page() costs
                    # ~390ms/call vs ~0 extra for handing a worker an already-open
                    # page (it just goto()s straight to its real target). Sized to
                    # the browser concurrency budget, not the full HTTP worker
                    # count — no point pooling pages that can never run concurrently.
                    page_pool = PagePool(browser_ctx, max_size=browser_concurrency)
            return browser_ctx

        _detail_t0 = time.perf_counter()

        async def process_link(link: str) -> dict | None:
            if domain_cache.should_skip_http_for_detail(link):
                # Smart cache: this domain has already shown (>=5 samples, >=80%
                # failure) that HTTP-only extraction never succeeds on its detail
                # pages — verified live on siemens.com and industrybuying.com in
                # sprint 2, where 11/11 candidates needed the browser and every
                # one paid for a doomed HTTP fetch + parse first. Skip straight
                # to the browser instead of re-proving what we already know.
                metrics.incr("http_detail_skipped_learned")
                fallback_reason = "learned_always_needs_browser"
            else:
                fetch_t0 = time.perf_counter()
                fr = await http_client.fetch(link)
                metrics.add_timing("http_fetch_ms", (time.perf_counter() - fetch_t0) * 1000)

                if fr.ok:
                    # Mines JSON-LD + spec tables + dl + label/value + accordions +
                    # documents + price semantics every time — JSON-LD success does
                    # not short-circuit the rest of the mining. The BeautifulSoup/lxml
                    # parse itself is the CPU-bound part (~800ms-1.2s measured live) —
                    # run in a separate process (see _PARSE_POOL) so it doesn't block
                    # this event loop or contend for the GIL with other workers'
                    # parses. needs_fallback/validity_score are cheap regex scans on
                    # already-fetched text, not worth a process hop.
                    parse_t0 = time.perf_counter()
                    loop = asyncio.get_running_loop()
                    data = await loop.run_in_executor(_PARSE_POOL, http_extractor.extract, fr.html, link)
                    need_fallback, fallback_reason = http_extractor.needs_fallback(data, fr.html)
                    domain_cache.record_http_detail_result(link, http_sufficient=not need_fallback)
                    if not need_fallback:
                        score, signals = http_extractor.validity_score(data, fr.html, link)
                        data['validity_score'] = score
                        data['validity_signals'] = signals
                        metrics.add_timing("parse_ms", (time.perf_counter() - parse_t0) * 1000)
                        metrics.incr("browser_navigations_avoided")
                        metrics.incr("http_rich_success" if data.get('specifications') or data.get('documents') else "http_core_success")
                        logger.info(f"[UNIVERSAL-HTTP] Sufficient via HTTP: {link}")
                        return data
                    metrics.add_timing("parse_ms", (time.perf_counter() - parse_t0) * 1000)
                else:
                    fallback_reason = fr.fail_reason or "http_failed"
                    domain_cache.record_http_detail_result(link, http_sufficient=False)

            if fallback_reason in _NO_BROWSER_CAN_FIX:
                # A definitive "this resource does not exist" response — a browser
                # navigating the same URL will see the same 404/410 from the same
                # server; every Playwright navigation must justify itself, and
                # this one can't (measured live: one stale discovered link forced
                # a ~10s browser launch for a page that was never going to load).
                metrics.incr("browser_fallback_skipped_definitive")
                return None

            if stop_event.is_set():
                # Smart cancellation — limit was already hit by another worker;
                # don't pay for a browser fallback whose result will be discarded.
                metrics.incr("browser_fallback_cancelled")
                return None

            metrics.incr("browser_fallbacks")
            metrics.incr(f"browser_fallback_reason:{fallback_reason}")
            logger.info(f"[UNIVERSAL-HTTP] Playwright fallback for {link} (reason={fallback_reason})")

            await get_browser_context()  # ensures page_pool is initialized
            async with browser_semaphore:
                page = await page_pool.acquire()
                metrics.incr("pages_acquired_from_pool" if page.url != "about:blank" else "pages_created")
                timed_out = False
                try:
                    metrics.incr("browser_navigations")
                    # Per-product hard deadline — measured live: a request that
                    # let individual navigations run up to 60s each turned into
                    # 461s total once several items needed the browser. 12s
                    # covers everything (goto + settle + evaluate); past that,
                    # cancel this one item and move on rather than blocking the
                    # queue for whatever's left of a minute.
                    return await asyncio.wait_for(self._extract_product(page, link), timeout=12.0)
                except asyncio.TimeoutError:
                    timed_out = True
                    metrics.incr("browser_deadline_exceeded")
                    logger.warning(f"[UNIVERSAL] Per-product deadline (12s) exceeded, skipping: {link}")
                    return None
                except Exception as e:
                    logger.error(f"[UNIVERSAL] Error on {link}: {e}")
                    return None
                finally:
                    if timed_out:
                        # Don't trust a page whose in-flight operation was just
                        # cancelled mid-navigation — discard rather than risk
                        # handing a worker a page in an inconsistent state.
                        # release() sees it's closed and shrinks the pool's
                        # capacity counter instead of re-queuing it, so a
                        # replacement gets created next time one's needed.
                        try:
                            await page.close()
                        except Exception:
                            pass
                    await page_pool.release(page)

        async def accept(res: dict | None, link: str) -> None:
            if not (isinstance(res, dict) and res.get('product_name')):
                return
            score = res.get('validity_score', 0)
            if score < settings.DETAIL_PAGE_VALIDITY_THRESHOLD:
                metrics.incr("invalid_page_count")
                neg = (res.get('validity_signals') or {}).get('negative') or []
                if 'challenge_page' in neg:
                    metrics.incr("challenge_pages_rejected")
                else:
                    metrics.incr("category_pages_rejected")
                logger.info(f"[UNIVERSAL-VALIDITY] Rejected {link} score={score} signals={neg}")
                return
            # Strip validity bookkeeping plus any underscore-prefixed internal
            # field (defense-in-depth — never let extractor-internal metadata
            # reach a public response regardless of which endpoint returns it).
            clean_res = {
                k: v for k, v in res.items()
                if v is not None and k not in ('validity_score', 'validity_signals')
                and not k.startswith('_')
            }
            async with results_lock:
                if len(results) >= limit:
                    return
                results.append(clean_res)
                if len(results) == 1:
                    metrics.mark_first_result()
                metrics.mark_last_result()
                if len(results) >= limit:
                    stop_event.set()

        async def extraction_worker():
            while True:
                link = await queue.get()
                try:
                    if link is None:
                        return
                    if stop_event.is_set():
                        continue
                    try:
                        res = await process_link(link)
                    except Exception as e:
                        logger.error(f"[UNIVERSAL] Worker error on {link}: {e}")
                        res = None
                    await accept(res, link)
                finally:
                    queue.task_done()

        worker_tasks = [asyncio.create_task(extraction_worker()) for _ in range(num_workers)]

        _discovery_t0 = time.perf_counter()
        try:
            http_used = False
            _seed_t0 = time.perf_counter()
            seed_fr = await http_client.fetch(url)
            metrics.add_timing("seed_fetch_ms", (time.perf_counter() - _seed_t0) * 1000)

            if seed_fr.ok:
                if http_discovery.is_product_detail_page(seed_fr.html):
                    http_used = True
                    seen.add(url)
                    await queue.put(url)
                    metrics.incr("queued_count")
                    metrics.incr("http_discovery_single_product")
                else:
                    # Universal Discovery Engine: technical-signal platform
                    # detection -> ordered strategy plugins (platform CSS,
                    # JSON-LD ItemList, embedded SSR state, generic anchor) ->
                    # first one that finds links wins. No per-platform if/else
                    # here — adding a platform means adding a strategy class in
                    # discovery/strategies/, not editing this call site. Same
                    # CPU-bound-work-off-the-event-loop reasoning as
                    # process_link() above, same process pool.
                    _cached_platform, _cached_strategy = domain_cache.get_discovery_hint(url)
                    if _cached_strategy:
                        metrics.incr("discovery_cache_hint_used")
                    loop = asyncio.get_running_loop()
                    disc_result = await loop.run_in_executor(
                        _PARSE_POOL, engine_discover, seed_fr.html, url, _cached_strategy
                    )
                    platform, links = disc_result.platform.value, disc_result.links
                    if links:
                        http_used = True
                        domain_cache.record_discovery(url, platform, disc_result.strategy)
                        metrics.incr("http_discovery_used")
                        metrics.incr(f"discovery_strategy:{disc_result.strategy}")
                        logger.info(f"[UNIVERSAL-HTTP] platform={platform} strategy={disc_result.strategy} found {len(links)} links on seed page (no browser opened)")

                        async def _enqueue(candidate_links: list[str]) -> int:
                            added = 0
                            for h in candidate_links:
                                if stop_event.is_set() or len(seen) >= discovery_budget:
                                    break
                                if h and h not in seen and h != url:
                                    seen.add(h)
                                    await queue.put(h)
                                    metrics.incr("queued_count")
                                    added += 1
                            return added

                        await _enqueue(links)

                        page_num = 2
                        while (len(seen) < discovery_budget and not stop_event.is_set()
                               and page_num <= settings.MAX_HTTP_DISCOVERY_PAGES):
                            next_url = http_discovery.build_pagination_url(url, platform, page_num)
                            fr2 = await http_client.fetch(next_url)
                            if not fr2.ok:
                                break
                            page_result = await loop.run_in_executor(_PARSE_POOL, engine_discover, fr2.html, next_url)
                            new_found = await _enqueue(page_result.links)
                            if new_found == 0:
                                break
                            page_num += 1
                    
            if not http_used:
                # HTTP fetch failed outright, or the seed page mined to zero product


              # links (a JS-rendered SPA) — the one case where a browser genuinely
                # earns its cost. Everything else above never touched Chromium.
                metrics.incr("browser_discovery_fallback")
                ctx = await get_browser_context()
                page = await ctx.new_page()
                metrics.incr("pages_created")
                try:
                    await self._browser_discovery(page, url, discovery_budget, seen, queue, stop_event)
                finally:
                    if not page.is_closed():
                        await page.close()

            metrics.add_timing("discovery_ms", (time.perf_counter() - _discovery_t0) * 1000)
            metrics.incr("discovered_count", len(seen))
            logger.info(f"[UNIVERSAL] Discovered {len(seen)} candidate links (limit={limit}, http_first={http_used}). Draining extraction queue...")
        finally:
            # Always unblock the workers, however discovery ended (naturally,
            # early-stopped, or via an exception) — otherwise they'd hang forever
            # waiting on an empty queue that nothing will ever fill again.
            for _ in range(num_workers):
                await queue.put(None)
            await asyncio.gather(*worker_tasks, return_exceptions=True)

        metrics.add_timing("detail_phase_ms", (time.perf_counter() - _detail_t0) * 1000)
        metrics.incr("extracted_count", len(results))

        if page_pool is not None:
            await page_pool.close()
        if browser_ctx is not None:
            await browser_ctx.close()

        return results[:limit]

    async def _browser_discovery(
        self, page: Page, url: str, discovery_budget: int,
        seen: set[str], queue: "asyncio.Queue[str | None]", stop_event: asyncio.Event,
    ) -> None:
        """Playwright-based discovery — the fallback path, used only when HTTP-first
        discovery in `scrape()` couldn't mine any product links from the raw HTML
        (JS-rendered SPA category page, or the HTTP fetch itself failed/was blocked).
        Unchanged scroll/paginate/extract logic from before the HTTP-first rework.
        """
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=30000)
            metrics.incr("browser_navigations")
        except Exception as e:
            logger.warning(f"[B2B-GOTO] Error navigating to {url}: {e}")

        await _settle(page)

        try:
            is_product_page = await page.evaluate("""
                () => document.querySelector('#product-addtocart-button, .product-info-main .tocart, .product-add-form .add-to-cart') !== null
            """)
        except Exception as e:
            if "context was destroyed" in str(e).lower() or "execution context" in str(e).lower():
                # Same challenge/interstitial navigation race as
                # _extract_product (verified live on smartshop.lk-ea.com) —
                # one short-wait retry instead of letting it crash the whole
                # request. If it fails again, fall through as "not a product
                # page" (safe default — worst case discovery finds nothing
                # and this request returns fewer results, not a 500).
                metrics.incr("navigation_race_retried")
                await page.wait_for_timeout(1500)
                try:
                    is_product_page = await page.evaluate("""
                        () => document.querySelector('#product-addtocart-button, .product-info-main .tocart, .product-add-form .add-to-cart') !== null
                    """)
                except Exception:
                    is_product_page = False
            else:
                raise

        if is_product_page:
            if url not in seen:
                seen.add(url)
                await queue.put(url)
                metrics.incr("queued_count")
            return

        platform = await SiteDetector.detect(page)
        logger.info(f"[B2B] Detected platform: {platform} for URL: {url}")

        page_num = 1
        base_url = url.split('?')[0]

        while len(seen) < discovery_budget and not stop_event.is_set():
            if page_num > 1:
                if platform == 'shopify':
                    next_url = f"{base_url}?page={page_num}"
                elif platform == 'woocommerce':
                    curr_base = base_url if base_url.endswith('/') else base_url + '/'
                    next_url = f"{curr_base}page/{page_num}/"
                else:
                    next_url = f"{base_url}?p={page_num}"

                logger.info(f"Navigating to page {page_num}: {next_url}")
                try:
                    await page.goto(next_url, wait_until="domcontentloaded", timeout=30000)
                    await _settle(page)
                except Exception as e:
                    logger.warning(f"[B2B-PAGINATION] Error navigating to {next_url}: {e}")
                    break

            # Smooth Auto-scroll to trigger lazy loading grids (Infinite Scroll)
            await page.evaluate("""
                async () => {
                    await new Promise((resolve) => {
                        let totalHeight = 0;
                        let distance = 300;
                        let scrolls = 0;
                        let timer = setInterval(() => {
                            let scrollHeight = document.body.scrollHeight;
                            window.scrollBy(0, distance);
                            totalHeight += distance;
                            scrolls += 1;
                            // Ensure we scroll at least 10 times to let DOM catch up, or stop if we hit absolute bottom
                            if(scrolls >= 15 || (scrolls >= 5 && totalHeight >= scrollHeight)){
                                clearInterval(timer);
                                resolve();
                            }
                        }, 150);
                    });
                }
            """)
            await _settle(page, timeout=1500)

            # Universal Link Extraction Strategy
            hrefs = await page.evaluate(f"""
                () => {{
                    const platform = '{platform}';
                    let links = [];

                    if (platform === 'magento') {{
                        links = Array.from(document.querySelectorAll(
                            '.product-item-info a.product-item-photo, ' +
                            '.product-item-info a.product-item-link, ' +
                            '.product-item a.product-item-photo, ' +
                            '.product-item a.product-item-link, ' +
                            'a.product-item-photo, ' +
                            'a.product-item-link, ' +
                            '.desktoptd1 a'
                        )).map(a => a.href);
                    }} else if (platform === 'shopify') {{
                        links = Array.from(document.querySelectorAll('.product-card a, .grid__item a[href*="/products/"]')).map(a => a.href);
                    }} else if (platform === 'woocommerce') {{
                        links = Array.from(document.querySelectorAll('ul.products li a.woocommerce-loop-product__link')).map(a => a.href);
                    }}

                    // Always apply basic sanity checks to ALL links
                    const allLinks = links.length > 0 ? links : Array.from(document.querySelectorAll('a'));

                    links = allLinks.filter(a => {{
                        const href = (typeof a === 'string' ? a : a.href).toLowerCase();
                        if (!href || href.includes('#') || href.includes('javascript:') || href.includes('mailto:') || href.includes('tel:')) return false;

                        const host = window.location.hostname;

                        // Domain specific logic
                        if (host.includes('industrybuying.com')) {{
                            return href.includes('industrybuying.com/') && href.split('-').length > 2 && !href.includes('/category/') && !href.includes('/brands/') && !href.includes('/brand/') && !href.includes('/offers/') && !href.match(/-[0-9]+$/);
                        }}
                        if (host.includes('justdial.com')) {{
                            return href.includes('justdial.com/') && !href.includes('/login') && !href.includes('analytics');
                        }}
                        if (host.includes('se.com')) {{
                            return href.includes('/product/') || href.includes('-id-');
                        }}
                        if (host.includes('siemens.com')) {{
                            return href.includes('/products/') && href.match(/[a-z0-9]{4,}-[a-z0-9]{4,}/);
                        }}
                        if (host.includes('smartshop.lk-ea.com')) {{
                            return href.includes('.html') && !href.includes('shop-by-category') && !href.includes('customer');
                        }}

                        if (host.includes('havells.com')) {{
                            return href.includes('.html') && !href.includes('category');
                        }}

                        // Reject utility links
                        const badKeywords = ['/cart', '/login', '/account', '/wishlist', '/compare', '/contact', '/about', '/checkout', '/search', 'grievance'];
                        if (badKeywords.some(kw => href.includes(kw))) return false;

                        // Must have a path (not just the homepage)
                        try {{
                            const urlObj = new URL(href);
                            if (urlObj.pathname === '/' || urlObj.pathname.length < 5) return false;
                        }} catch(e) {{}}

                        // If links were pre-selected by Magento/Shopify logic, keep them if they passed above checks
                        if (links.length > 0) return true;

                        // Otherwise (Fallback), require product patterns
                        if (href.includes('/product') || href.includes('/p/') || href.includes('/item/')) return true;

                        if (a.querySelector) {{
                            const hasImage = a.querySelector('img') !== null;
                            const parentHasProductClass = a.closest('[class*="product-item"], [class*="product-card"], .product-item, .product-card, [class*="grid"] [class*="product"]') !== null;
                            return hasImage || parentHasProductClass;
                        }}
                        return false;
                    }}).map(a => typeof a === 'string' ? a : a.href);

                    // Deduplicate before returning
                    return [...new Set(links)];
                }}
            """)

            if not hrefs:
                break

            new_links_found = 0
            for h in hrefs:
                if stop_event.is_set():
                    break
                # Prevent adding the exact category URL itself, but allow other links
                if h and h not in seen and h != url and h != base_url:
                    seen.add(h)
                    await queue.put(h)
                    metrics.incr("queued_count")
                    new_links_found += 1
                    if len(seen) >= discovery_budget:
                        break

            if new_links_found == 0:
                break  # No new products found, probably reached the end

            page_num += 1

    async def _extract_product(self, page: Page, url: str) -> dict:
        """Extract detailed specs from a single B2B product page."""
        for attempt in range(2):  # one retry for challenge/interstitial navigation races
            try:
                if page.url != url or attempt > 0:
                    # Sprint-4 fix: was timeout=60000. A single hung navigation could
                    # block a worker for a full minute — measured live as a direct
                    # contributor to a 461s request (browser_concurrency=3 meant a
                    # handful of 60s-timeout navigations serialized into minutes).
                    # 10s matches this project's own adaptive-timeout guidance (never
                    # 60s); the outer per-product 12s deadline (see process_link) is
                    # the hard backstop regardless of what happens here.
                    await page.goto(url, wait_until="domcontentloaded", timeout=10000)
                    await _settle(page, timeout=1800)
            except Exception as e:
                logger.warning(f"[B2B-PRODUCT-GOTO] Failed to navigate to {url}: {e}")
                if "net::" in str(e) or "NameNotResolved" in str(e) or "ERR_" in str(e) or "Timeout" in str(e):
                    return {}

            try:
                data = await self._evaluate_product(page)
                break
            except Exception as e:
                if attempt == 0 and ("context was destroyed" in str(e).lower() or "execution context" in str(e).lower()):
                    # Verified live on smartshop.lk-ea.com: a bot-challenge/
                    # interstitial resolves via a client-side redirect shortly
                    # after domcontentloaded, tearing down the JS context
                    # mid-evaluate. One short-wait retry lets the real page
                    # settle before extracting instead of failing the item
                    # outright on what's really a timing race, not a dead page.
                    metrics.incr("navigation_race_retried")
                    logger.info(f"[B2B-PRODUCT-EVAL] Navigation race on {url}, retrying once after settle")
                    await page.wait_for_timeout(1500)
                    continue
                logger.warning(f"[B2B-PRODUCT-EVAL] Giving up on {url}: {e}")
                return {}
        return data

    async def _evaluate_product(self, page: Page) -> dict:
        return await page.evaluate(r"""
            () => {
                const clean = t => t ? t.replace(/\s+/g, ' ').trim() : null;
                
                let result = {
                    url: window.location.href,
                    product_name: null,
                    sku: null,
                    price_with_tax: null,
                    base_price: null,
                    gst: null,
                    currency: null,
                    category: null,
                    image: null,
                    images: [],
                    pdf_url: null,
                    documents: [],
                    specifications: {},
                    brand: null,
                    model: null,
                    reference_no: null,
                    ampere_rating: null,
                    breaking_capacity: null,
                    no_of_poles: null,
                    tripping_type: null,
                    protection_type: null,
                    rated_voltage: null
                };

                const absUrl = (u) => {
                    if (!u) return null;
                    try { return new URL(u, window.location.href).href; } catch (e) { return null; }
                };
                const isPlaceholderImg = (u) => {
                    if (!u) return true;
                    const low = u.toLowerCase();
                    if (low.endsWith('.svg')) return true;  // site UI icons are almost never real product photos
                    const junkWords = ['placeholder', 'blank.', 'spinner', 'loading.', '1x1', 'pixel.', '/logo',
                        'sprite', 'icon', 'avatar', 'arrow', 'chevron', 'badge', '/svg/', 'watermark',
                        'cart', 'search-', 'call.', 'email-', 'delivery-vehicle', 'credit-card', 'faq-',
                        'website-logo', 'category-menu', 'whatsapp', 'share.', 'request-for-quote',
                        'seller-banner', 'consumer-protection', 'security-payment', 'return-box'];
                    return junkWords.some(w => low.includes(w));
                };
                const isChromeElement = (el) => {
                    // Skip images that live in header/nav/footer/menu/trust-badge chrome, not real content.
                    let node = el;
                    for (let i = 0; i < 8 && node; i++) {
                        const tag = (node.tagName || '').toLowerCase();
                        const cls = (node.className && typeof node.className === 'string') ? node.className.toLowerCase() : '';
                        if (['header', 'nav', 'footer'].includes(tag)) return true;
                        if (/\b(header|navbar|nav-|footer|topbar|menu|badge|assurance|trust|guarantee|payment|delivery-promise)\b/.test(cls)) return true;
                        node = node.parentElement;
                    }
                    return false;
                };
                const isIconSized = (el) => {
                    // Trust badges/utility icons are laid out small; real product photos aren't.
                    // naturalWidth===0 means not-yet-loaded (lazy) — give those the benefit of the doubt.
                    const w = el.naturalWidth || el.offsetWidth || parseInt(el.getAttribute('width') || '0', 10);
                    return w > 0 && w < 80;
                };

                // Try parsing JSON-LD structured data first for clean metadata
                try {
                    const scripts = Array.from(document.querySelectorAll('script[type="application/ld+json"]'));
                    for (const script of scripts) {
                        try {
                            let data;
                            try {
                                // Real JSON-LD is virtually always valid JSON as-is — try that first.
                                data = JSON.parse(script.textContent.trim());
                            } catch (e0) {
                                // Fallback only: naively stripping "//" as a comment would also
                                // mangle "https://" inside string values (e.g. "@context":
                                // "https://schema.org/" — verified live on a real site), so this
                                // path is a last resort, not the default.
                                let text = script.textContent;
                                text = text.replace(/(?<!:)\/\/.*/g, '');
                                text = text.replace(/\/\*[\s\S]*?\*\//g, '');
                                data = JSON.parse(text.trim());
                            }

                            const extractFromProduct = (prod) => {
                                if (prod.name) result.product_name = clean(prod.name);
                                if (prod.sku) result.sku = clean(prod.sku);
                                if (prod.brand) {
                                    if (typeof prod.brand === 'string') result.brand = clean(prod.brand);
                                    else if (prod.brand.name) result.brand = clean(prod.brand.name);
                                }
                                if (prod.manufacturer) {
                                    if (typeof prod.manufacturer === 'string') result.brand = clean(prod.manufacturer);
                                    else if (prod.manufacturer.name) result.brand = clean(prod.manufacturer.name);
                                }
                                if (prod.image) {
                                    let imgs = typeof prod.image === 'string' ? [prod.image] : (Array.isArray(prod.image) ? prod.image : []);
                                    for (const im of imgs) {
                                        let a = absUrl(typeof im === 'string' ? im : im.url);
                                        if (a && !isPlaceholderImg(a) && !result.images.includes(a)) result.images.push(a);
                                    }
                                    if (!result.image && result.images.length > 0) result.image = result.images[0];
                                }
                                if (prod.category) result.category = clean(typeof prod.category === 'string' ? prod.category : prod.category.name || '');
                                if (prod.offers) {
                                    let offer = Array.isArray(prod.offers) ? prod.offers[0] : prod.offers;
                                    if (offer.price) {
                                        let currency = offer.priceCurrency || '₹';
                                        result.base_price = currency + clean(offer.price.toString());
                                        result.currency = offer.priceCurrency || result.currency;
                                    }
                                }
                                if (prod.additionalProperty && Array.isArray(prod.additionalProperty)) {
                                    for (const p of prod.additionalProperty) {
                                        if (p.name && p.value) result.specifications[clean(p.name).toLowerCase()] = clean(String(p.value));
                                    }
                                }
                            };

                            if (data) {
                                if (data['@type'] === 'Product') {
                                    extractFromProduct(data);
                                } else if (Array.isArray(data)) {
                                    for (const item of data) {
                                        if (item['@type'] === 'Product') extractFromProduct(item);
                                    }
                                } else if (data['@graph'] && Array.isArray(data['@graph'])) {
                                    for (const item of data['@graph']) {
                                        if (item['@type'] === 'Product') extractFromProduct(item);
                                    }
                                }
                            }
                        } catch (e) {
                            // script parse error
                        }
                    }
                } catch (e) {
                    // JSON-LD general error
                }

                // 1. Basic Info
                if (!result.product_name) {
                    let h1 = document.querySelector('h1.page-title, h1.product_title, h1.product-title, h1[itemprop="name"], h1');
                    if (h1) result.product_name = clean(h1.innerText);
                }
                if (!result.product_name) result.product_name = document.title;

                if (!result.sku) {
                    let skuEl = document.querySelector('.product.attribute.sku .value, .product.attribute.product-sku-top .value, .product-sku-top .value, [itemprop="sku"], .sku_wrapper .sku, .product-sku');
                    if (skuEl) result.sku = clean(skuEl.innerText);
                }

                // 2. Pricing
                if (!result.price_with_tax) {
                    let finalPrice = document.querySelector('.price-wrapper .price, [data-price-type="finalPrice"] .price, .woocommerce-Price-amount, .price-item--sale, [itemprop="price"], .product-price, .sellingPrice, .discountedPrice, .price-box .price, span.price, .rs');
                    if (finalPrice) result.price_with_tax = clean(finalPrice.innerText);
                }

                if (!result.base_price) {
                    let basePrice = document.querySelector('.price-wrapper[data-price-type="basePrice"] .price, .old-price .price, .price-item--regular, del .woocommerce-Price-amount, .listPrice, .mrp, .original-price');
                    if (basePrice) result.base_price = clean(basePrice.innerText);
                }
                
                // Advanced Heuristic: find price by currency symbol if classes failed.
                // Not India-only — Shopify/WooCommerce stores are just as often $, €, £.
                if (!result.price_with_tax) {
                    // \b before the letter-based codes stops false hits inside ordinary words
                    // (e.g. "years", "stars" both contain "rs" but never at a word boundary).
                    const currencyPattern = /(₹|\bRs\.?|\bINR|\$|\bUSD|€|\bEUR|£|\bGBP)\s*[\d,]+(?:\.\d+)?/i;
                    let priceEl = Array.from(document.querySelectorAll('div, span, strong, p, h2, h3')).find(e => {
                        if (e.children.length > 2) return false;
                        let t = e.innerText;
                        return t && currencyPattern.test(t) && /\d{2,}/.test(t);
                    });
                    if (priceEl) {
                        let m = priceEl.innerText.match(new RegExp(currencyPattern.source, 'i'));
                        if (m) result.price_with_tax = m[0].replace(/\s+/g, '');
                    }
                }

                // IndustryBuying Specific Fallback (Safe because it's scoped by hostname)
                if (!result.price_with_tax && window.location.hostname.includes('industrybuying')) {
                    let ibPrice = Array.from(document.querySelectorAll('strong.font-semibold')).find(e => /^\d{1,3}(?:,\d{3})*(?:\.\d+)?$/.test(e.innerText.trim()));
                    if (ibPrice) result.price_with_tax = '₹' + ibPrice.innerText.trim();
                }

                // Try to find GST in text
                let gstEl = Array.from(document.querySelectorAll('span, div, p')).find(e => /GST/i.test(e.innerText) && /%/.test(e.innerText));
                if (gstEl) {
                    let m = gstEl.innerText.match(/(\d+%?)\s*GST/i);
                    if (m) result.gst = m[1];
                }

                // 3. Media — gather every plausible product image, not just one
                const gallerySelectors = '.gallery-placeholder img, [itemprop="image"], .product-image-gallery img, ' +
                    '.product-gallery img, .pdp-image img, .image-grid-image img, [class*="gallery"] img, ' +
                    '[class*="product-thumb"] img, [class*="product-image"] img';
                for (const el of document.querySelectorAll(gallerySelectors)) {
                    if (isChromeElement(el) || isIconSized(el)) continue;
                    const cand = el.getAttribute('data-lazy-src') || el.getAttribute('data-src') ||
                        el.getAttribute('srcset')?.split(',')[0]?.trim()?.split(' ')[0] || el.src || el.getAttribute('src');
                    const a = absUrl(cand);
                    if (a && !isPlaceholderImg(a) && !result.images.includes(a)) result.images.push(a);
                }
                if (result.images.length === 0) {
                    // Fallback: any reasonably-sized, non-chrome <img> that isn't obviously a UI/icon asset.
                    // Deliberately conservative — an empty images[] is preferable to nav/footer icon junk.
                    for (const img of document.querySelectorAll('img')) {
                        if (isChromeElement(img) || isIconSized(img)) continue;
                        const cand = img.getAttribute('data-lazy-src') || img.getAttribute('data-src') || img.src;
                        const a = absUrl(cand);
                        if (a && !isPlaceholderImg(a) && (img.naturalWidth === 0 || img.naturalWidth > 150) && !result.images.includes(a)) {
                            result.images.push(a);
                        }
                    }
                }
                // IndustryBuying Specific Image Fallback (Safe because it's scoped by hostname)
                if (result.images.length === 0 && window.location.hostname.includes('industrybuying')) {
                    let ibImg = Array.from(document.querySelectorAll('img')).find(img => img.src && img.src.includes('/products/') && !img.src.includes('/thumb/'));
                    if (!ibImg) ibImg = document.querySelector('img[src*="/products/"]');
                    if (ibImg) result.images.push(absUrl(ibImg.src));
                }
                if (result.images.length > 0) {
                    // Prefer a URL that looks like real product photography (product path or
                    // long numeric/SKU-shaped filename) as the primary image, over the first
                    // array entry — action-icon assets sometimes slip past the filters above.
                    const looksLikeProduct = result.images.find(u => /\/(products?|catalog|media|pim|uploads?)\//i.test(u) || /\d{5,}/.test(u));
                    result.image = looksLikeProduct || result.images[0];
                }

                // Documents — PDFs, datasheets, brochures, manuals, spec sheets.
                // Site-wide legal boilerplate (privacy policy, terms, disclosure) lives in the
                // footer and isn't about this product — skip it rather than mislabel it.
                const docKeywords = /datasheet|brochure|catalog|manual|technical sheet|spec(ification)? sheet|download/i;
                const legalJunk = /privacy|terms|disclosure|transparency act|cookie polic|accessibility|refund polic|return polic|shipping polic/i;
                const seenDocs = new Set();
                for (const a of document.querySelectorAll('a[href]')) {
                    if (isChromeElement(a)) continue;
                    const href = a.getAttribute('href') || '';
                    const text = clean(a.innerText) || '';
                    if (legalJunk.test(text) || legalJunk.test(href)) continue;
                    const isPdf = /\.pdf(\?|$)/i.test(href);
                    if (!isPdf && !docKeywords.test(text) && !docKeywords.test(href)) continue;
                    const full = absUrl(href);
                    if (!full || seenDocs.has(full)) continue;
                    seenDocs.add(full);
                    result.documents.push({ url: full, type: isPdf ? 'pdf' : 'document', label: text || null });
                    if (!result.pdf_url && isPdf) result.pdf_url = full;
                }

                // Category — breadcrumb trail, excluding "Home"
                const crumbEl = document.querySelector('.breadcrumb, .breadcrumbs, [class*="breadcrumb"], nav[aria-label="breadcrumb"]');
                if (crumbEl) {
                    const parts = Array.from(crumbEl.querySelectorAll('a, span')).map(e => clean(e.innerText)).filter(t => t && !/^home$/i.test(t));
                    if (parts.length) result.category = parts[parts.length - 1];
                }

                // 4. Technical Specs
                // We'll scrape all tables and definition lists
                const specMap = {};
                
                // Parse standard tables
                const rows = document.querySelectorAll('table tr, .additional-attributes tr');
                for (const row of rows) {
                    const th = row.querySelector('th, td.label');
                    const td = row.querySelector('td.data, td:not(.label)');
                    if (th && td) {
                        let key = clean(th.innerText).toLowerCase();
                        let val = clean(td.innerText);
                        specMap[key] = val;
                    }
                }

                // Also check definition lists
                const dls = document.querySelectorAll('dl');
                for (const dl of dls) {
                    const dts = dl.querySelectorAll('dt');
                    const dds = dl.querySelectorAll('dd');
                    dts.forEach((dt, idx) => {
                        if (dds[idx]) {
                            specMap[clean(dt.innerText).toLowerCase()] = clean(dds[idx].innerText);
                        }
                    });
                }

                // Map specific keys to our schema and keep the rest in 'specifications'
                // Named-field promotion + a generic attribute bag for everything else.
                // specMap already carries every table/dl pair we found — nothing here is invented,
                // we're just also copying known-shape values into typed fields for convenience.
                result.attributes = {};
                for (const [k, v] of Object.entries(specMap)) {
                    const cleanKey = k.trim().toLowerCase();

                    // Domain-specific fields (electrical components — kept for backward compat)
                    if (/brand/i.test(cleanKey) || cleanKey === 'manufacturer') result.brand = v;
                    if (/model/i.test(cleanKey)) result.model = v;
                    if (/reference/i.test(cleanKey) || /part no/i.test(cleanKey) || /catalog no/i.test(cleanKey) || /cat\.? number/i.test(cleanKey)) result.reference_no = v;
                    if (/ampere|current/i.test(cleanKey) && !/leakage|insulation/i.test(cleanKey)) result.ampere_rating = v;
                    if (/breaking/i.test(cleanKey) && !/service|ics/i.test(cleanKey)) result.breaking_capacity = v;
                    if (/poles|pole/i.test(cleanKey)) result.no_of_poles = v;
                    if (/tripping|release|curve/i.test(cleanKey)) result.tripping_type = v;
                    if (/protection|ip/i.test(cleanKey)) result.protection_type = v;
                    if (/voltage/i.test(cleanKey) && /operational|operating|rated/i.test(cleanKey) && !/insulation|impulse/i.test(cleanKey)) result.rated_voltage = v;

                    // Generic vocabulary — applies to any product category, not just electrical.
                    // These land in `attributes` (typed bag) in addition to the raw `specifications` dump below.
                    const genericMap = [
                        [/^voltage$|voltage rating/i, 'voltage'],
                        [/wattage|^watt|power rating/i, 'wattage'],
                        [/dimension|size \(l/i, 'dimensions'],
                        [/^material$|material type/i, 'material'],
                        [/^colou?r$/i, 'color'],
                        [/^weight$|net weight/i, 'weight'],
                        [/pressure rating|^pressure$/i, 'pressure'],
                        [/^capacity$/i, 'capacity'],
                        [/frequency/i, 'frequency'],
                        [/^size$/i, 'size'],
                        [/compatib/i, 'compatibility'],
                        [/warranty/i, 'warranty'],
                        [/country of origin/i, 'country_of_origin'],
                        [/pack size|pack of/i, 'pack_size'],
                        [/model number|model no/i, 'model_number'],
                        [/technical standard|standard compliance/i, 'technical_standard'],
                        [/certification|certificate/i, 'certification'],
                    ];
                    for (const [pattern, field] of genericMap) {
                        if (pattern.test(cleanKey)) { result.attributes[field] = v; break; }
                    }

                    result.specifications[k] = v;
                }

                // 5. Fallbacks for null values
                if (!result.sku && result.reference_no) result.sku = result.reference_no;
                if (!result.reference_no && result.sku) result.reference_no = result.sku;
                
                // Model extraction from name
                if (!result.model && result.product_name) {
                    let nameWords = result.product_name.split(/[\s,]+/);
                    for (let word of nameWords) {
                        let cleanWord = word.trim().replace(/[(),;]/g, '');
                        if (/[A-Z]+.*\d+|\d+.*[A-Z]+/i.test(cleanWord) && cleanWord.length >= 3 && cleanWord.length <= 25) {
                            if (/^\d+(a|ka|v|p|w|hz|kw)$/i.test(cleanWord) || /^ip\d+$/i.test(cleanWord)) continue;
                            result.model = cleanWord;
                            break;
                        }
                    }
                }
                if (!result.model && result.sku) result.model = result.sku;
                
                if (!result.gst && result.price_with_tax && result.base_price) {
                    let pTax = parseFloat(result.price_with_tax.replace(/[^0-9.]/g, ''));
                    let pBase = parseFloat(result.base_price.replace(/[^0-9.]/g, ''));
                    if (pBase > 0 && pTax > pBase) {
                        let pct = Math.round(((pTax - pBase) / pBase) * 100);
                        if (pct > 0) result.gst = pct + "%";
                    }
                }

                // Brand fallback from name
                if (!result.brand && result.product_name) {
                    const nameLower = result.product_name.toLowerCase();
                    if (nameLower.includes("lauritz knudsen") || nameLower.includes("l&t")) {
                        result.brand = "Lauritz Knudsen";
                    } else if (nameLower.includes("siemens")) {
                        result.brand = "Siemens";
                    } else if (nameLower.includes("schneider")) {
                        result.brand = "Schneider";
                    } else if (nameLower.includes("abb")) {
                        result.brand = "ABB";
                    } else if (nameLower.includes("havells")) {
                        result.brand = "Havells";
                    } else if (nameLower.includes("legrand")) {
                        result.brand = "Legrand";
                    }
                }

                if (!result.price_with_tax && result.base_price) result.price_with_tax = result.base_price;
                if (!result.base_price && result.price_with_tax) result.base_price = result.price_with_tax;

                if (!result.currency && result.price_with_tax) {
                    if (result.price_with_tax.includes('₹') || /\bRs\.?\b/.test(result.price_with_tax)) result.currency = 'INR';
                    else if (result.price_with_tax.includes('$')) result.currency = 'USD';
                    else if (result.price_with_tax.includes('€')) result.currency = 'EUR';
                    else if (result.price_with_tax.includes('£')) result.currency = 'GBP';
                }

                // ── Detail-page validity scoring ─────────────────────────
                // Cheap — reuses signals already computed above plus a few direct DOM
                // checks on the page we already loaded. No extra navigation.
                let validityScore = 0;
                const posSignals = [];
                const negSignals = [];

                let hasProductJsonLd = false;
                try {
                    for (const s of document.querySelectorAll('script[type="application/ld+json"]')) {
                        if (/"@type"\s*:\s*"?Product|"@type"\s*:\s*\[[^\]]*Product/.test(s.textContent)) { hasProductJsonLd = true; break; }
                    }
                } catch (e) {}
                if (hasProductJsonLd) { validityScore += 3; posSignals.push('product_jsonld'); }
                if (result.sku || result.reference_no) { validityScore += 2; posSignals.push('sku_or_reference'); }
                if (result.model) { validityScore += 1; posSignals.push('model'); }
                if (result.price_with_tax && /\d/.test(result.price_with_tax)) { validityScore += 2; posSignals.push('valid_price'); }
                if (document.querySelector('#product-addtocart-button, .product-add-form .add-to-cart, [class*="add-to-cart" i], button[class*="addtocart" i], [class*="buy-now" i]')) {
                    validityScore += 2; posSignals.push('add_to_cart');
                }
                if (Object.keys(result.specifications || {}).length > 0) { validityScore += 2; posSignals.push('spec_table'); }
                if (result.images.length > 0) { validityScore += 1; posSignals.push('gallery'); }
                if (result.documents.length > 0) { validityScore += 1; posSignals.push('pdf_datasheet'); }
                const canonicalEl = document.querySelector('link[rel="canonical"]');
                if (canonicalEl && canonicalEl.href && canonicalEl.href.split('/').filter(Boolean).length >= 4) {
                    validityScore += 1; posSignals.push('canonical_detail_url');
                }

                // URL-shape signal — works even on sites with no semantic class names at all
                // (e.g. Tailwind-atomic markup). Product detail URLs usually end in a dense
                // alphanumeric SKU/ID; category-hub URLs usually end in a short plain number/word.
                const lastSegment = window.location.pathname.split('/').filter(Boolean).pop() || '';
                const lastToken = lastSegment.split('-').pop() || '';
                if (/[a-z]/i.test(lastToken) && /\d/.test(lastToken) && lastToken.length >= 6) {
                    validityScore += 1; posSignals.push('sku_shaped_url');
                } else if (/^\d+$/.test(lastToken) && lastToken.length > 0 && lastToken.length <= 6) {
                    validityScore -= 1; negSignals.push('numeric_id_url');
                }

                // Distinct-price-count signal — also class-name-independent. A single detail
                // page rarely shows more than a couple of distinct prices (price + MRP/EMI);
                // a grid/listing page shows one per card.
                const priceMatches = ((document.body.innerText || '').match(/(₹|\$|€|£)\s?[\d,]+(\.\d+)?/g) || []);
                const uniquePriceCount = new Set(priceMatches).size;
                if (uniquePriceCount >= 6) { validityScore -= 2; negSignals.push('many_distinct_prices:' + uniquePriceCount); }

                const cardLikeCount = document.querySelectorAll(
                    '[class*="product-item"], [class*="product-card"], .product-item, .product-card'
                ).length;
                if (cardLikeCount >= 8) { validityScore -= 3; negSignals.push('repeated_cards:' + cardLikeCount); }
                if (document.querySelector('.pagination, [class*="pagination"], nav[aria-label*="pagination" i]')) {
                    validityScore -= 1; negSignals.push('pagination_controls');
                }
                const bodyTextSample = (document.body.innerText || '').toLowerCase().slice(0, 2000);
                if (/\b\d+\s+(results?|items?|products?)\s+(found|available)\b/.test(bodyTextSample)) {
                    validityScore -= 2; negSignals.push('search_result_count');
                }
                if (document.querySelector('[class*="filter-sidebar" i], [class*="filters" i], [class*="sort-by" i], [class*="sortby" i]')) {
                    validityScore -= 1; negSignals.push('filter_sidebar');
                }
                const challengeWords = ['access denied', 'are you human', 'captcha', 'security check', 'robot check'];
                if (challengeWords.some(k => bodyTextSample.includes(k))) { validityScore -= 5; negSignals.push('challenge_page'); }
                const soft404Words = ['nothing to see here', 'page not found', '404 error', 'we couldn\'t find', 'no longer available'];
                const titleLower = (result.product_name || '').toLowerCase();
                if (soft404Words.some(k => bodyTextSample.includes(k) || titleLower.includes(k))) {
                    // A soft-404 can still carry a generic image/price from an unrelated
                    // "you might like" widget, which would otherwise pass as a real product.
                    validityScore -= 6; negSignals.push('soft_404_page');
                }
                if ((document.body.innerText || '').trim().length < 200) { validityScore -= 3; negSignals.push('empty_shell'); }

                result.validity_score = validityScore;
                result.validity_signals = { positive: posSignals, negative: negSignals };

                return result;
            }
        """)
