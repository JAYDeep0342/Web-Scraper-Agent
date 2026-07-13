"""Isolate whether the slow concurrent fetches inside the real agent pipeline are
caused by (a) WindowsProactorEventLoopPolicy, or (b) something in the shared
utils/http_client.py module itself — by exercising that exact production code
path (not a fresh ad-hoc client) against the same real URLs.
"""
import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.stdout.reconfigure(encoding="utf-8")

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

from utils import http_client

URLS = [
    "https://www.eleczo.com/b32415g5155j213-tdk-epcos-1-5-mfd-440-volt-ac-mfd-capacitor.html",
    "https://www.eleczo.com/tdk-epcos-1-mfd-440v-ac-fan-capacitor-b32415g5105j213.html",
    "https://www.eleczo.com/tdk-epcos-2-25-mfd-440v-ac-fan-capacitor-b32415g5225j213.html",
    "https://www.eleczo.com/tdk-epcos-2-5-mfd-440v-ac-fan-capacitor-b32415g5255j213.html",
    "https://www.eleczo.com/tdk-epcos-3-15-mfd-440v-ac-fan-capacitor-b32415g5315j213.html",
    "https://www.eleczo.com/tdk-epcos-4-mfd-440v-ac-fan-capacitor-b32415g5405j213.html",
    "https://www.eleczo.com/tdk-epcos-5-mfd-450v-ac-motor-run-capacitor-b32328e6505j-18.html",
    "https://www.eleczo.com/tdk-epcos-8-mfd-450v-ac-motor-run-capacitor-b32320e6805j-10.html",
    "https://www.eleczo.com/tdk-epcos-10-mfd-440v-ac-motor-run-capacitor-b32327s5106j-10.html",
    "https://www.eleczo.com/tdk-epcos-4-mfd-250v-ac-lighting-capacitor-b32327d1405j-19.html",
]


async def fetch_one(url):
    t0 = time.perf_counter()
    fr = await http_client.fetch(url)
    ms = (time.perf_counter() - t0) * 1000
    return ms, fr.status, fr.fail_reason


async def main():
    t0 = time.perf_counter()
    results = await asyncio.gather(*[fetch_one(u) for u in URLS])
    wall = (time.perf_counter() - t0) * 1000
    times = [r[0] for r in results]
    print(f"PRODUCTION http_client.fetch(), asyncio.gather (unbounded concurrency={len(URLS)}), Proactor policy:")
    print(f"  wall_ms={wall:.1f}  avg_ms={sum(times)/len(times):.1f}  min={min(times):.1f}  max={max(times):.1f}")
    for ms, status, reason in results:
        print(f"    {ms:8.1f}ms  status={status} reason={reason}")


if __name__ == "__main__":
    asyncio.run(main())
