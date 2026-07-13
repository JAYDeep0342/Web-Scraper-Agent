"""Server-rendered HTML mining — platform-specific CSS selectors for the
platforms the underlying HTML actually predicts a DOM shape for, plus a
theme-agnostic generic fallback. Reuses the proven, already-benchmarked
selectors/helpers in agents/http_discovery.py rather than re-deriving them —
only the two platforms that module never supported (OpenCart, PrestaShop) get
new selector logic here.
"""
from bs4 import BeautifulSoup

from agents import http_discovery as hd
from discovery.context import DiscoveryContext
from discovery.platform import Platform
from discovery.strategies.base import DiscoveryStrategy

# Default-theme selectors, same spirit as http_discovery's magento/shopify/
# woocommerce ones: the stock theme's markup convention, not a per-site hack.
_NEW_PLATFORM_SELECTORS: dict[Platform, str] = {
    Platform.OPENCART: (
        '.product-thumb a[href*="product_id"], '
        '.product-layout a[href*="product_id"], '
        '.product-thumb .caption a'
    ),
    Platform.PRESTASHOP: (
        '.product-miniature a.thumbnail, '
        '.product-miniature a.product-title, '
        'article.product-miniature a[href]'
    ),
}

_MINEABLE = {Platform.MAGENTO, Platform.SHOPIFY, Platform.WOOCOMMERCE, Platform.OPENCART, Platform.PRESTASHOP}


class PlatformHtmlMiningStrategy(DiscoveryStrategy):
    name = "platform_html"

    def applies(self, ctx: DiscoveryContext) -> bool:
        return ctx.platform in _MINEABLE

    def discover(self, ctx: DiscoveryContext) -> list[str]:
        if ctx.platform in _NEW_PLATFORM_SELECTORS:
            soup = BeautifulSoup(ctx.html, "lxml")
            links, seen = [], set()
            for a in soup.select(_NEW_PLATFORM_SELECTORS[ctx.platform]):
                href = hd._clean_href(a.get("href", ""), ctx.url)
                if href and href not in seen:
                    seen.add(href)
                    links.append(href)
            return links

        # magento/shopify/woocommerce — proven selectors already live here
        soup = BeautifulSoup(ctx.html, "lxml")
        return hd._mine_platform_links(soup, ctx.platform.value, ctx.url)


class GenericHtmlAnchorStrategy(DiscoveryStrategy):
    """Last HTTP-only resort: theme-independent anchor heuristic. Always
    applicable — it's the strategy that runs when nothing more specific did."""
    name = "generic_html"

    def applies(self, ctx: DiscoveryContext) -> bool:
        return True

    def discover(self, ctx: DiscoveryContext) -> list[str]:
        soup = BeautifulSoup(ctx.html, "lxml")
        return hd._mine_generic_links(soup, ctx.url)
