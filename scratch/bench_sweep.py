"""Sweep settings.UNIVERSAL_DETAIL_CONCURRENCY against the real (fixed)
UniversalAgent pipeline, pool pre-warmed each time, same real URL. Reports
wall-clock per level so a concurrency choice is picked from evidence, not
assumption.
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
from agents.universal_agent import UniversalAgent, _PARSE_POOL
from config import settings
from utils import metrics

URL = "https://www.eleczo.com/capacitors/ac-mfd-capacitor.html"
LIMIT = 10


async def warm():
    loop = asyncio.get_running_loop()
    await asyncio.gather(*[loop.run_in_executor(_PARSE_POOL, sum, [1, 2, 3]) for _ in range(os.cpu_count() or 4)])


async def one_run(concurrency: int):
    settings.UNIVERSAL_DETAIL_CONCURRENCY = concurrency
    m = metrics.start()
    async with BrowserManager() as bm:
        agent = UniversalAgent(bm)
        t0 = time.perf_counter()
        results = await agent.scrape(URL, limit=LIMIT)
        wall_ms = (time.perf_counter() - t0) * 1000
    print(f"concurrency={concurrency:>2}  wall_ms={wall_ms:8.1f}  products={len(results)}  "
          f"discovery_ms={m.timings.get('discovery_ms',0):.0f}  http_fetch_sum_ms={m.timings.get('http_fetch_ms',0):.0f}  "
          f"parse_sum_ms={m.timings.get('parse_ms',0):.0f}")
    return wall_ms


async def main():
    await warm()
    for c in (6, 10, 16):
        await one_run(c)


if __name__ == "__main__":
    asyncio.run(main())
