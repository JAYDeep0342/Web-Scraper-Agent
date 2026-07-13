"""Real cProfile run against a live request — Task 10. No assumptions about
what's hot; this is what the profiler actually says.
"""
import asyncio
import cProfile
import io
import os
import pstats
import sys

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
    async with BrowserManager() as bm:
        agent = UniversalAgent(bm)
        results = await agent.scrape(URL, limit=10)
    return results


def main():
    profiler = cProfile.Profile()
    profiler.enable()
    results = asyncio.run(run())
    profiler.disable()

    print(f"products={len(results)}")
    s = io.StringIO()
    ps = pstats.Stats(profiler, stream=s).sort_stats("cumulative")
    ps.print_stats(25)
    print(s.getvalue())

    print("\n=== BY TOTAL (SELF) TIME — the actual CPU hot spots, not just call-tree depth ===")
    s2 = io.StringIO()
    ps2 = pstats.Stats(profiler, stream=s2).sort_stats("tottime")
    ps2.print_stats(20)
    print(s2.getvalue())


if __name__ == "__main__":
    main()
