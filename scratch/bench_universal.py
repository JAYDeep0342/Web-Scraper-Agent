"""Benchmark harness — calls UniversalAgent.scrape() directly (no FastAPI/uvicorn
layer) against a real URL and prints the full per-request metrics breakdown plus
wall-clock time. Used to produce real before/after numbers for the HTTP-first
discovery rework — never hand-wave a number, always run this.

Usage:
    python scratch/bench_universal.py <url> <limit> [label]
"""
import asyncio
import logging
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.stdout.reconfigure(encoding="utf-8")

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s", datefmt="%H:%M:%S")
# quiet the noisy per-link logs for a cleaner benchmark run; flip to INFO to debug
logging.getLogger("b2b-agent").setLevel(logging.WARNING)
logging.getLogger("http-client").setLevel(logging.WARNING)

from browser.browser_manager import BrowserManager
from agents.universal_agent import UniversalAgent
from utils import metrics


async def run(url: str, limit: int, label: str, warm_pool: bool = False):
    if warm_pool:
        import os
        from agents.universal_agent import _PARSE_POOL
        loop = asyncio.get_running_loop()
        t_warm = time.perf_counter()
        await asyncio.gather(*[loop.run_in_executor(_PARSE_POOL, sum, [1, 2, 3]) for _ in range(os.cpu_count() or 4)])
        print(f"[pool pre-warmed in {(time.perf_counter()-t_warm)*1000:.1f} ms — simulating a long-running server that already paid this cost at startup]")

    m = metrics.start()
    async with BrowserManager() as bm:
        agent = UniversalAgent(bm)
        t0 = time.perf_counter()
        results = await agent.scrape(url, limit=limit)
        wall_ms = (time.perf_counter() - t0) * 1000

    print(f"\n===== BENCHMARK: {label} =====")
    print(f"url={url} limit={limit}")
    print(f"products_returned={len(results)}")
    print(f"wall_clock_ms={wall_ms:.1f}  ({wall_ms/1000:.2f}s)")
    summary = m.summary()
    for k in sorted(summary):
        print(f"  {k} = {summary[k]}")
    have_specs = sum(1 for r in results if r.get("specifications"))
    have_images = sum(1 for r in results if r.get("images") or r.get("image"))
    have_price = sum(1 for r in results if r.get("price_with_tax") or r.get("base_price"))
    have_docs = sum(1 for r in results if r.get("documents"))
    print(f"data_quality: specs={have_specs}/{len(results)} images={have_images}/{len(results)} price={have_price}/{len(results)} docs={have_docs}/{len(results)}")
    for r in results[:3]:
        print(f"  sample: {r.get('product_name')!r} price={r.get('price_with_tax') or r.get('base_price')!r} specs={len(r.get('specifications') or {})} imgs={len(r.get('images') or [])}")
    return wall_ms, summary, results


if __name__ == "__main__":
    url = sys.argv[1] if len(sys.argv) > 1 else "https://www.eleczo.com/capacitors/ac-mfd-capacitor.html"
    limit = int(sys.argv[2]) if len(sys.argv) > 2 else 10
    label = sys.argv[3] if len(sys.argv) > 3 else "run"
    warm = (sys.argv[4] if len(sys.argv) > 4 else "").lower() == "warm"
    asyncio.run(run(url, limit, label, warm_pool=warm))
