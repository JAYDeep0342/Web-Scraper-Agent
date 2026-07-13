"""One-shot technical fingerprint of the 7 sprint-2 validation sites — real HTTP
GETs, no assumptions. Looks for the actual signals a platform detector would key
on: framework markers, embedded state objects, JSON-LD, and whether product-like
links exist in the raw server-rendered HTML at all (tells us whether HTTP
discovery is even viable before we design around it).
"""
import re
import sys

import httpx
import ssl

sys.stdout.reconfigure(encoding="utf-8")

ctx = ssl.create_default_context()
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-IN,en;q=0.9,hi;q=0.8",
}

SIGNALS = {
    "shopify": r"cdn\.shopify\.com|Shopify\.theme|window\.Shopify",
    "magento": r"x-magento-init|data-mage-init|Magento_Theme|Mage\.Cookies",
    "woocommerce": r"woocommerce|wp-content/plugins/woocommerce",
    "opencart": r"catalog/view/theme|route=product|OpenCart",
    "prestashop": r"prestashop|PrestaShop",
    "nextjs": r"__NEXT_DATA__|_next/static",
    "nuxt": r"__NUXT__|_nuxt/",
    "react": r"react-dom|data-reactroot|__REACT",
    "angular": r"ng-version|angular\.js|\[ng-",
    "vue": r"__VUE__|data-v-|vue\.js",
    "json_ld": r'"@type"\s*:\s*"Product"|"@type"\s*:\s*"ItemList"',
    "embedded_state": r"window\.__[A-Za-z_]+__\s*=|__APOLLO_STATE__|__INITIAL_STATE__",
    "wordpress": r"wp-content|wp-json",
}

URLS = [
    "https://smartshop.lk-ea.com/",
    "https://eshop.se.com/in/",
    "https://www.siemens.com/en-gb/products/low-voltage/",
    "https://havells.com/switches/modular-range.html",
    "https://www.industrybuying.com/",
    "https://www.eleczo.com/",
    "https://justdial.com/",
]


def probe(url: str):
    r = httpx.get(url, timeout=15, follow_redirects=True, verify=ctx, headers=HEADERS)
    html = r.text
    hits = [name for name, pat in SIGNALS.items() if re.search(pat, html, re.I)]

    # crude product-link density check — anchors containing common product-ish
    # path fragments, just to see if *anything* product-shaped exists server-side
    product_like = len(re.findall(r'href="[^"]*(?:/product|/p/|/item/|/dp/)[^"]*"', html, re.I))
    total_anchors = len(re.findall(r"<a\s", html, re.I))

    print(f"\n{url}")
    print(f"  size={len(html)} bytes  status={r.status_code}  final_url={r.url}")
    print(f"  signals: {hits or '(none matched)'}")
    print(f"  anchors: {total_anchors} total, {product_like} product-shaped")


for u in URLS:
    try:
        probe(u)
    except Exception as e:
        print(f"\n{u}\n  FAILED: {type(e).__name__}: {e}")
