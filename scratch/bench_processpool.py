"""Threads made parsing worse (GIL contention on a 4-core box). Test whether a
ProcessPoolExecutor (true multi-core parallelism, no GIL) actually helps for the
CPU-bound http_extractor.extract() step, before deciding to keep or drop it.
"""
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.stdout.reconfigure(encoding="utf-8")

import httpx
import ssl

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


def _extract_worker(html_and_url):
    # module-level, picklable — imports inside so child processes (spawned fresh
    # on Windows) don't need the parent's already-imported state
    from agents import http_extractor
    html, url = html_and_url
    return http_extractor.extract(html, url)


def fetch_all():
    ctx = ssl.create_default_context()
    htmls = []
    with httpx.Client(headers=HEADERS, verify=ctx, timeout=15, follow_redirects=True) as c:
        for u in URLS:
            r = c.get(u)
            htmls.append((r.text, u))
    return htmls


def main():
    print("Fetching real pages once (not timed)...")
    htmls = fetch_all()
    print(f"Fetched {len(htmls)} pages, sizes={[len(h) for h,_ in htmls]}")

    from agents import http_extractor
    print("\nSequential (current, synchronous) baseline:")
    t0 = time.perf_counter()
    for html, url in htmls:
        http_extractor.extract(html, url)
    seq_ms = (time.perf_counter() - t0) * 1000
    print(f"  sequential total: {seq_ms:.1f} ms  ({seq_ms/len(htmls):.1f} ms/page avg)")

    for workers in (2, 4, 8):
        with ProcessPoolExecutor(max_workers=workers) as pool:
            # warm up the pool (pay spawn cost once, outside the timed region)
            list(pool.map(_extract_worker, htmls[:1]))
            t0 = time.perf_counter()
            results = list(pool.map(_extract_worker, htmls))
            pool_ms = (time.perf_counter() - t0) * 1000
        print(f"  ProcessPoolExecutor(workers={workers}) warm: {pool_ms:.1f} ms  ({pool_ms/len(htmls):.1f} ms/page avg, wall)")

    print("\nProcessPoolExecutor cold-start cost (fresh pool, no warm-up):")
    t0 = time.perf_counter()
    with ProcessPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(_extract_worker, htmls))
    cold_ms = (time.perf_counter() - t0) * 1000
    print(f"  cold total (incl. process spawn): {cold_ms:.1f} ms")


if __name__ == "__main__":
    main()
