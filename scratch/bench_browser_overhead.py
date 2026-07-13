"""Measure the real cost of context/page creation+teardown before deciding
whether pooling them is worth the added complexity — per the sprint's own
rule, no assumptions.
"""
import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.stdout.reconfigure(encoding="utf-8")

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

import logging
logging.basicConfig(level=logging.WARNING)

from browser.browser_manager import BrowserManager


async def main():
    async with BrowserManager() as bm:
        await bm.start()  # pay launch cost outside the timed region

        # Context creation cost
        N = 5
        t0 = time.perf_counter()
        contexts = []
        for _ in range(N):
            ctx = await bm.new_context(block_resources=True)
            contexts.append(ctx)
        ctx_create_ms = (time.perf_counter() - t0) * 1000
        print(f"new_context() x{N}: {ctx_create_ms:.1f}ms total, {ctx_create_ms/N:.1f}ms avg")

        t0 = time.perf_counter()
        for ctx in contexts:
            await ctx.close()
        ctx_close_ms = (time.perf_counter() - t0) * 1000
        print(f"context.close() x{N}: {ctx_close_ms:.1f}ms total, {ctx_close_ms/N:.1f}ms avg")

        # Page creation cost within one warm context
        ctx = await bm.new_context(block_resources=True)
        M = 10
        t0 = time.perf_counter()
        pages = []
        for _ in range(M):
            p = await ctx.new_page()
            pages.append(p)
        page_create_ms = (time.perf_counter() - t0) * 1000
        print(f"page.new_page() x{M}: {page_create_ms:.1f}ms total, {page_create_ms/M:.1f}ms avg")

        t0 = time.perf_counter()
        for p in pages:
            await p.close()
        page_close_ms = (time.perf_counter() - t0) * 1000
        print(f"page.close() x{M}: {page_close_ms:.1f}ms total, {page_close_ms/M:.1f}ms avg")

        # Reusing ONE page for M navigations (goto instead of new_page+close) —
        # what pooling would actually buy us, compared directly
        page2 = await ctx.new_page()
        t0 = time.perf_counter()
        for _ in range(M):
            try:
                await page2.goto("about:blank", timeout=5000)
            except Exception:
                pass
        reuse_ms = (time.perf_counter() - t0) * 1000
        print(f"reuse one page, goto(about:blank) x{M}: {reuse_ms:.1f}ms total, {reuse_ms/M:.1f}ms avg")
        await page2.close()
        await ctx.close()


if __name__ == "__main__":
    asyncio.run(main())
