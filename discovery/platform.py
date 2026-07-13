"""Platform classification — pure function of TechSignals, never a URL/domain
check. Ordered rules: framework/CMS signals are checked before the softer
content-shape reads (directory/manufacturer), because a site can legitimately
be "Magento AND look like a manufacturer" (eshop.se.com is exactly that) and
the concrete platform is the more actionable classification for strategy
selection.
"""
from enum import Enum

from discovery.signals import TechSignals


class Platform(str, Enum):
    MAGENTO = "magento"
    SHOPIFY = "shopify"
    WOOCOMMERCE = "woocommerce"
    OPENCART = "opencart"
    PRESTASHOP = "prestashop"
    NEXTJS = "nextjs"
    NUXT = "nuxt"
    REACT_SPA = "react_spa"
    ANGULAR_SPA = "angular_spa"
    VUE_SPA = "vue_spa"
    DIRECTORY = "directory"
    MANUFACTURER = "manufacturer"
    STATIC_HTML = "static_html"
    UNKNOWN = "unknown"


# Checked in order — first match wins. E-commerce/CMS platform signals are the
# most specific and reliable, so they outrank the generic JS-framework signals
# (a Shopify or Magento storefront often also matches "react"/"vue" on some
# sub-component, but the platform signal is the one that actually predicts URL
# conventions and DOM shape).
_ORDERED_RULES: list[tuple[str, Platform]] = [
    ("shopify", Platform.SHOPIFY),
    ("magento", Platform.MAGENTO),
    ("woocommerce", Platform.WOOCOMMERCE),
    ("opencart", Platform.OPENCART),
    ("prestashop", Platform.PRESTASHOP),
    ("nextjs", Platform.NEXTJS),
    ("nuxt", Platform.NUXT),
]


def classify(signals: TechSignals) -> Platform:
    for flag_name, platform in _ORDERED_RULES:
        if signals.flags.get(flag_name):
            return platform

    # Directory: many LocalBusiness/Organization JSON-LD entries on one page is
    # a technical signal a real catalog page doesn't produce (a product page
    # has ~1 Product node; a directory results page has dozens of listings).
    if signals.local_business_count >= 3:
        return Platform.DIRECTORY

    # Manufacturer: corporate multi-locale sites (dozens of hreflang variants
    # of the same path) is a real, technical, content-independent signal —
    # verified live on siemens.com — distinct from a catalog/category page,
    # which doesn't carry a same-page language-variant grid.
    if signals.hreflang_count >= 10:
        return Platform.MANUFACTURER

    if signals.flags.get("react"):
        return Platform.REACT_SPA
    if signals.flags.get("angular"):
        return Platform.ANGULAR_SPA
    if signals.flags.get("vue"):
        return Platform.VUE_SPA

    if signals.anchor_count > 0:
        return Platform.STATIC_HTML

    return Platform.UNKNOWN
