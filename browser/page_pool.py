"""Reusable-page pool — measured live before building: `context.new_page()`
costs ~390ms/call, while handing a worker an already-open page (which then
just `goto()`s straight to its real target, no intermediate reset needed —
`_extract_product` already does `if page.url != url: goto(url)`) costs
essentially nothing extra. On a request with N browser-fallback items, that's
up to N * ~360ms of pure page-creation overhead this pool avoids.

Bounded to the caller's concurrency — a page is either checked out by exactly
one worker or sitting idle in the pool, never shared concurrently (Playwright
pages aren't safe for concurrent navigation from multiple callers).
"""
import asyncio

from playwright.async_api import BrowserContext, Page


class PagePool:
    def __init__(self, context: BrowserContext, max_size: int):
        self.context = context
        self.max_size = max_size
        self._idle: asyncio.Queue[Page] = asyncio.Queue()
        self._created = 0
        self._lock = asyncio.Lock()

    async def acquire(self) -> Page:
        if not self._idle.empty():
            page = self._idle.get_nowait()
            if not page.is_closed():
                return page
            # a pooled page died (e.g. crashed/OOM-killed by the browser) —
            # don't hand back a dead page, fall through to create a replacement
            async with self._lock:
                self._created -= 1

        async with self._lock:
            if self._created < self.max_size:
                self._created += 1
                return await self.context.new_page()

        # at capacity — wait for someone to release one rather than exceeding
        # max_size (which would defeat the point: bounded resource usage)
        while True:
            page = await self._idle.get()
            if not page.is_closed():
                return page
            async with self._lock:
                self._created -= 1
                if self._created < self.max_size:
                    self._created += 1
                    return await self.context.new_page()

    async def release(self, page: Page) -> None:
        if page.is_closed():
            async with self._lock:
                self._created -= 1
            return
        await self._idle.put(page)

    async def close(self) -> None:
        while not self._idle.empty():
            page = self._idle.get_nowait()
            try:
                if not page.is_closed():
                    await page.close()
            except Exception:
                pass
