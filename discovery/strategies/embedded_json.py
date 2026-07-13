"""Embedded JSON state — the strategy that doesn't exist yet anywhere else in
this codebase. Modern SSR frameworks (Next.js, Nuxt, and hand-rolled
`window.__INITIAL_STATE__`/Apollo hydration) serialize the page's data as JSON
directly into the initial HTML response, even though the *rendering* is done
client-side in JS. That data is available over plain HTTP — no browser needed
— if you know where to look and how to walk it generically.

Verified live on justdial.com: `__NEXT_DATA__.props.pageProps.results` is a
real array of listing objects, present in the raw HTML with zero JS execution.
This walker is intentionally framework-agnostic — it doesn't know "results" is
the key; it looks for the *shape* (a list of dicts that each carry a
URL-like field and a name-like field), so the same code works for a
differently-named key on a different Next.js/Nuxt site without edits.
"""
import json
import re
from urllib.parse import urljoin

from discovery.context import DiscoveryContext
from discovery.strategies.base import DiscoveryStrategy

_NEXT_DATA_RE = re.compile(
    r'<script\s+id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>', re.S | re.I
)
_WINDOW_STATE_RE = re.compile(
    r'window\.(__NUXT__|__INITIAL_STATE__|__APOLLO_STATE__)\s*=\s*(\{.*?\});?\s*(?:</script>|\n)',
    re.S,
)

_URL_KEYS = ("url", "href", "link", "permalink", "productUrl", "pageUrl", "detailUrl")
_SLUG_KEYS = ("slug", "handle")
_NAME_KEYS = ("name", "title", "productName", "businessName", "displayName", "shopName")

_MAX_DEPTH = 6
_MAX_NODES = 20_000


def _extract_json_blobs(html: str) -> list[dict]:
    blobs = []
    m = _NEXT_DATA_RE.search(html)
    if m:
        try:
            blobs.append(json.loads(m.group(1)))
        except Exception:
            pass
    for m in _WINDOW_STATE_RE.finditer(html):
        try:
            blobs.append(json.loads(m.group(2)))
        except Exception:
            continue
    return blobs


def _looks_like_entry(d: dict) -> str | None:
    """Returns the URL string if `d` looks like a listing/product entry, else None."""
    for key in _URL_KEYS:
        v = d.get(key)
        if isinstance(v, str) and (v.startswith("/") or v.startswith("http")) and any(d.get(k) for k in _NAME_KEYS):
            return v
    for key in _SLUG_KEYS:
        v = d.get(key)
        if isinstance(v, str) and re.match(r'^[a-z0-9][a-z0-9-]{2,}$', v, re.I) and any(d.get(k) for k in _NAME_KEYS):
            return "/" + v.lstrip("/")
    return None


def _find_entry_arrays(node, depth: int, budget: list[int]) -> list[list[str]]:
    """Walks `node`, returns raw URL strings for every list-of-entry-dicts found."""
    if depth > _MAX_DEPTH or budget[0] <= 0:
        return []
    budget[0] -= 1

    found: list[list[str]] = []
    if isinstance(node, list):
        if node and all(isinstance(x, dict) for x in node[:5]):
            urls = [u for x in node if isinstance(x, dict) and (u := _looks_like_entry(x))]
            if len(urls) >= 2:
                found.append(urls)
                return found  # don't descend into an array we already trust
        for item in node:
            found.extend(_find_entry_arrays(item, depth + 1, budget))
    elif isinstance(node, dict):
        for v in node.values():
            found.extend(_find_entry_arrays(v, depth + 1, budget))
    return found


class EmbeddedJsonStrategy(DiscoveryStrategy):
    name = "embedded_json"

    def applies(self, ctx: DiscoveryContext) -> bool:
        return ctx.signals.flags.get("nextjs") or ctx.signals.flags.get("nuxt") or ctx.signals.flags.get("embedded_state")

    def discover(self, ctx: DiscoveryContext) -> list[str]:
        candidates: list[list[str]] = []
        for blob in _extract_json_blobs(ctx.html):
            candidates.extend(_find_entry_arrays(blob, 0, [_MAX_NODES]))
        if not candidates:
            return []
        # Prefer the single largest array — the real listing, not an incidental
        # small array of related/nav entries elsewhere in the state tree.
        best = max(candidates, key=len)
        seen, links = set(), []
        for raw in best:
            full = urljoin(ctx.url, raw)
            if full not in seen:
                seen.add(full)
                links.append(full)
        return links
