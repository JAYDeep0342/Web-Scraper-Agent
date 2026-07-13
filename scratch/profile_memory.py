"""Real tracemalloc run against a live request — Task 11. Finds actual
allocations, not assumed ones.
"""
import asyncio
import os
import sys
import tracemalloc

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.stdout.reconfigure(encoding="utf-8")

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

import logging
logging.basicConfig(level=logging.WARNING)

from browser.browser_manager import BrowserManager
from agents.universal_agent import UniversalAgent, _PARSE_POOL

URL = "https://havells.com/switches/modular-range.html"


async def warm():
    loop = asyncio.get_running_loop()
    await asyncio.gather(*[loop.run_in_executor(_PARSE_POOL, sum, [1, 2, 3]) for _ in range(os.cpu_count() or 4)])


async def run():
    await warm()
    tracemalloc.start(15)
    snap_before = tracemalloc.take_snapshot()

    async with BrowserManager() as bm:
        agent = UniversalAgent(bm)
        results = await agent.scrape(URL, limit=10)

    snap_after = tracemalloc.take_snapshot()
    current, peak = tracemalloc.get_traced_memory()
    print(f"products={len(results)}")
    print(f"current_traced_mb={current/1024/1024:.2f}  peak_traced_mb={peak/1024/1024:.2f}")

    print("\n=== TOP 20 ALLOCATIONS BY SIZE (in-process only — process-pool workers are separate interpreters) ===")
    top_stats = snap_after.compare_to(snap_before, "lineno")
    for stat in top_stats[:20]:
        print(stat)

    print("\n=== TOP 10 BY LINE, WITH TRACEBACK ===")
    top_line = snap_after.statistics("lineno")[:10]
    for stat in top_line:
        print(stat)


if __name__ == "__main__":
    asyncio.run(run())
