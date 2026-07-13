"""Isolate HTTP fetch latency from the Playwright pipeline entirely — pure httpx,
same client config as utils/http_client.py — to find out whether the ~6-7s/request
average seen in the agent benchmark is client-side contention, TLS handshake cost,
or server-side throttling under concurrency. Sweeps concurrency levels against the
SAME url set so numbers are comparable.

Usage: python scratch/bench_concurrency.py
"""
import asyncio
import ssl
import sys
import time

import httpx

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

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-IN,en;q=0.9,hi;q=0.8",
}


async def fetch_one(client: httpx.AsyncClient, sem: asyncio.Semaphore, url: str):
    async with sem:
        t0 = time.perf_counter()
        try:
            r = await client.get(url)
            ms = (time.perf_counter() - t0) * 1000
            return ms, r.status_code, len(r.text)
        except Exception as e:
            ms = (time.perf_counter() - t0) * 1000
            return ms, f"ERR:{type(e).__name__}", 0


async def sweep(concurrency: int, fresh_client: bool):
    ctx = ssl.create_default_context()
    async with httpx.AsyncClient(
        headers=HEADERS, follow_redirects=True,
        timeout=httpx.Timeout(connect=5.0, read=15.0, write=5.0, pool=5.0),
        limits=httpx.Limits(max_connections=50, max_keepalive_connections=20),
        verify=ctx,
    ) as client:
        sem = asyncio.Semaphore(concurrency)
        t0 = time.perf_counter()
        results = await asyncio.gather(*[fetch_one(client, sem, u) for u in URLS])
        wall = (time.perf_counter() - t0) * 1000
    times = [r[0] for r in results]
    statuses = [r[1] for r in results]
    print(f"concurrency={concurrency:>2}  wall_ms={wall:8.1f}  avg_req_ms={sum(times)/len(times):7.1f}  "
          f"min={min(times):7.1f}  max={max(times):7.1f}  sum_ms={sum(times):8.1f}  statuses={statuses}")
    return wall


async def main():
    print("Sequential single-connection warm baseline (concurrency=1, repeated x3):")
    for _ in range(3):
        await sweep(1, True)
    print()
    print("Concurrency sweep (fresh client + fresh connections each level, same 10 URLs):")
    for c in (2, 4, 6, 8, 10, 12, 16):
        await sweep(c, True)


if __name__ == "__main__":
    asyncio.run(main())
