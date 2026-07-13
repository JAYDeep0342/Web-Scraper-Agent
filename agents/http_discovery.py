"""HTTP-first listing discovery — mines product links from server-rendered
category/listing HTML without ever opening a browser.

Playwright-based scrolling discovery exists for a reason: some storefronts render
their product grid client-side (React/Vue SPA) and there is genuinely nothing to
mine from the raw HTML. But most B2B/Magento/WooCommerce/Shopify catalog pages
server-render the grid — verified live on Eleczo (Magento): the category HTML
already contains every `li.product-item` link with zero JS execution needed.

This module is the "try HTTP first" half of that decision. It never guesses —
it mines what's actually in the HTML (platform-specific selectors, JSON-LD
ItemList, and a generic anchor heuristic) and reports back how many links it
found. The caller decides whether that's "enough" to skip the browser entirely.
"""

import re
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from utils import http_client

# ---------------------------------------------------------------------------
# Platform detection — string-search on raw HTML, mirrors SiteDetector's DOM
# checks but needs no browser/page.evaluate round-trip.
# ---------------------------------------------------------------------------

_SHOPIFY_RE = re.compile(r'cdn\.shopify\.com|Shopify\.theme|window\.Shopify', re.I)
_MAGENTO_RE = re.compile(r'x-magento-init|data-mage-init|Magento_Theme|Mage\.Cookies', re.I)
_WOOCOMMERCE_RE = re.compile(r'woocommerce|wp-content/plugins/woocommerce', re.I)


def detect_platform(html: str) -> str:
    if _SHOPIFY_RE.search(html):
        return 'shopify'
    if _MAGENTO_RE.search(html):
        return 'magento'
    if _WOOCOMMERCE_RE.search(html):
        return 'woocommerce'
    return 'generic'


# ---------------------------------------------------------------------------
# Product-detail-page detection — so a direct product URL never gets treated
# as a listing page and sent through link mining.
# ---------------------------------------------------------------------------

_PRODUCT_PAGE_MARKER_RE = re.compile(
    r'id=["\']product-addtocart-button["\']|'      # Magento PDP — unique id, never on listing cards
    r'class=["\'][^"\']*\bproduct-info-main\b[^"\']*["\']|'  # Magento PDP wrapper
    r'product-add-form[^>]{0,200}add-to-cart|'      # WooCommerce single-product form
    r'action=["\']/cart/add["\']',                  # Shopify single-product add-to-cart form
    re.I,
)


def is_product_detail_page(html: str) -> bool:
    return bool(_PRODUCT_PAGE_MARKER_RE.search(html))


# ---------------------------------------------------------------------------
# Link mining
# ---------------------------------------------------------------------------

_BAD_PATH_KEYWORDS = (
    '/cart', '/login', '/account', '/wishlist', '/compare', '/contact', '/about',
    '/checkout', '/search', 'grievance', 'javascript:', 'mailto:', 'tel:',
    # Collection/nav/content paths — never a single product page on any platform,
    # verified live: a Shopify mega-menu's ItemList/image-tile links resolve to
    # these and were otherwise indistinguishable from real product links by the
    # generic image/card heuristic alone.
    '/collections/', '/pages/', '/policies/', '/blogs/',
)


def _clean_href(href: str, base_url: str) -> str | None:
    if not href or '#' in href[:1]:
        return None
    low = href.lower()
    if any(kw in low for kw in _BAD_PATH_KEYWORDS):
        return None
    full = urljoin(base_url, href)
    parsed = urlparse(full)
    if not parsed.scheme.startswith('http'):
        return None
    if len(parsed.path) < 2:
        return None
    return full


def _mine_platform_links(soup: BeautifulSoup, platform: str, base_url: str) -> list[str]:
    selectors = {
        'magento': (
            'li.product-item a.product-item-photo, li.product-item a.product-item-link, '
            '.product-item-info a.product-item-photo, .product-item-info a.product-item-link, '
            '.products-grid a.product-item-photo, .products-grid a.product-item-link'
        ),
        # Theme-agnostic on purpose: unlike Magento/WooCommerce, Shopify's
        # `/products/<handle>` URL shape is a platform guarantee, not a theme
        # convention — scoping to specific card/grid CSS classes (as WooCommerce's
        # selector does) broke on a real store using a custom theme with different
        # class names, silently falling through to the much looser generic miner.
        'shopify': 'a[href*="/products/"]',
        'woocommerce': 'ul.products li.product a.woocommerce-loop-product__link, ul.products li.product a[href], a[href*="/product/"]',
    }.get(platform)
    if not selectors:
        return []
    links = []
    seen = set()
    for a in soup.select(selectors):
        href = _clean_href(a.get('href', ''), base_url)
        if href and href not in seen:
            seen.add(href)
            links.append(href)
    return links


_PRODUCT_URL_SHAPE_RE = re.compile(r'/product|/p/|/item/', re.I)


def _looks_like_product_url(href: str) -> bool:
    return bool(_PRODUCT_URL_SHAPE_RE.search(href))


def _mine_jsonld_itemlist(soup: BeautifulSoup, base_url: str) -> list[str]:
    """`ItemList` schema isn't exclusively used for product grids — verified live
    on a real Shopify store: it also backs the site-nav mega-menu (a list of
    `/pages/...` and `/collections/...` entries, not products). Trusting every
    ItemList blindly fed non-product URLs into the pipeline, which then failed
    extraction and forced an avoidable Playwright fallback — so entries are only
    kept when the URL itself is product-shaped, same bar as the generic miner.
    """
    import json
    links = []
    seen = set()
    for script in soup.find_all('script', attrs={'type': 'application/ld+json'}):
        raw = script.string or script.get_text()
        if not raw or 'ItemList' not in raw:
            continue
        try:
            data = json.loads(raw.strip())
        except Exception:
            continue
        candidates = data if isinstance(data, list) else [data]
        for d in candidates:
            if not isinstance(d, dict) or d.get('@type') != 'ItemList':
                continue
            for item in (d.get('itemListElement') or []):
                if not isinstance(item, dict):
                    continue
                raw_url = item.get('url') or (item.get('item') or {}).get('url') if isinstance(item.get('item'), dict) else item.get('url')
                if not raw_url or not _looks_like_product_url(raw_url):
                    continue
                href = _clean_href(raw_url, base_url)
                if href and href not in seen:
                    seen.add(href)
                    links.append(href)
    return links


def _mine_generic_links(soup: BeautifulSoup, base_url: str) -> list[str]:
    """Last resort: any anchor that's product-shaped by URL pattern or sits inside
    a product-card-like container. Mirrors UniversalAgent's Playwright JS fallback
    heuristic so both discovery paths agree on what "looks like a product" means."""
    links = []
    seen = set()
    for a in soup.find_all('a', href=True):
        href = _clean_href(a['href'], base_url)
        if not href or href in seen:
            continue
        low = href.lower()
        is_product_shaped = '/product' in low or '/p/' in low or '/item/' in low
        has_image = a.find('img') is not None
        parent_is_card = a.find_parent(class_=re.compile(r'product-item|product-card', re.I)) is not None
        if is_product_shaped or has_image or parent_is_card:
            seen.add(href)
            links.append(href)
    return links


def discover_links_from_html(html: str, url: str) -> tuple[str, list[str]]:
    """Returns (platform, links) mined from one already-fetched HTML page."""
    soup = BeautifulSoup(html, 'lxml')
    platform = detect_platform(html)

    links = _mine_platform_links(soup, platform, url)
    links += [l for l in _mine_jsonld_itemlist(soup, url) if l not in links]
    if not links:
        links = _mine_generic_links(soup, url)

    base = url.split('?')[0]
    links = [l for l in links if l.split('?')[0].rstrip('/') != base.rstrip('/')]
    return platform, links


def build_pagination_url(base_url: str, platform: str, page_num: int) -> str:
    base = base_url.split('?')[0]
    if platform == 'shopify':
        return f"{base}?page={page_num}"
    if platform == 'woocommerce':
        curr_base = base if base.endswith('/') else base + '/'
        return f"{curr_base}page/{page_num}/"
    return f"{base}?p={page_num}"


async def discover(url: str, discovery_budget: int, max_pages: int = 6) -> tuple[bool, list[str]]:
    """Full HTTP-only discovery: fetch the seed page, mine links, paginate via
    plain GETs until `discovery_budget` links are found or a page yields nothing
    new. Returns (ok, links) — ok=False means the HTML had no minable product
    links at all (likely a JS-rendered SPA) and the caller should fall back to
    Playwright-based discovery instead.
    """
    fr = await http_client.fetch(url)
    if not fr.ok:
        return False, []

    platform, links = discover_links_from_html(fr.html, url)
    if not links:
        return False, []

    seen = set(links)
    page_num = 2
    while len(seen) < discovery_budget and page_num <= max_pages:
        next_url = build_pagination_url(url, platform, page_num)
        fr = await http_client.fetch(next_url)
        if not fr.ok:
            break
        _, page_links = discover_links_from_html(fr.html, next_url)
        new_links = [l for l in page_links if l not in seen]
        if not new_links:
            break
        for l in new_links:
            seen.add(l)
            links.append(l)
        page_num += 1

    return True, links
