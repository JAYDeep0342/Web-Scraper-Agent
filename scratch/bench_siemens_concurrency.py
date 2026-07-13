"""Direct A/B on the SAME noisy machine, back to back, so ambient CPU load
(confirmed ~85-98% from processes outside this session) affects both runs
similarly — isolates whether browser_concurrency=3 vs a higher value actually
changes Siemens' wall-clock, rather than comparing against a different
session's numbers with a different noise profile.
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
import agents.universal_agent as ua
from agents.universal_agent import UniversalAgent, _PARSE_POOL
from utils import metrics

URL = "https://www.siemens.com/en-gb/products/low-voltage/"


async def warm():
    loop = asyncio.get_running_loop()
    await asyncio.gather(*[loop.run_in_executor(_PARSE_POOL, sum, [1, 2, 3]) for _ in range(os.cpu_count() or 4)])


async def one_run(label: str, forced_concurrency: int | None):
    if forced_concurrency is not None:
        # patch the NAME BOUND INSIDE agents.universal_agent's own namespace —
        # it imported the function by name, so patching the source module's
        # attribute alone wouldn't affect the already-bound reference.
        ua.recommended_browser_concurrency = lambda: forced_concurrency
    m = metrics.start()
    async with BrowserManager() as bm:
        agent = UniversalAgent(bm)
        t0 = time.perf_counter()
        results = await agent.scrape(URL, limit=10)
        wall_ms = (time.perf_counter() - t0) * 1000
    print(f"[{label}] wall_ms={wall_ms:.1f}  products={len(results)}  "
          f"browser_navigations={m.counters.get('browser_navigations', 0)}  "
          f"cpu_now={m.summary().get('system', {}).get('cpu_percent')}")
    return wall_ms


async def main():
    await warm()
    await one_run("concurrency=3 (current adaptive default on this machine)", 3)
    await one_run("concurrency=8 (closer to sprint-2's implicit 10)", 8)


if __name__ == "__main__":
    asyncio.run(main())
