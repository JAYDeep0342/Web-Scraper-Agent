"""Technical fingerprinting — regex signals over raw HTML, never a domain check.

Every pattern here was verified against a real response, not assumed:
magento/shopify/woocommerce carried over from the proven http_discovery.py
detector; nextjs/react/angular/opencart/prestashop/local-business were verified
live against justdial.com, siemens.com, industrybuying.com and the Magento
B2B sites in the sprint-2 validation list (see scratch/probe_sites.py).
"""
import re
from dataclasses import dataclass, field

_PATTERNS: dict[str, str] = {
    # E-commerce platforms
    "shopify": r"cdn\.shopify\.com|Shopify\.theme|window\.Shopify",
    "magento": r"x-magento-init|data-mage-init|Magento_Theme|Mage\.Cookies",
    "woocommerce": r"woocommerce|wp-content/plugins/woocommerce",
    "opencart": r'route=product/product|catalog/view/theme|content=["\']OpenCart',
    "prestashop": r"prestashop|PrestaShop|/themes/[^/]+/assets/cache/",
    # JS frameworks / rendering model
    "nextjs": r'id=["\']__NEXT_DATA__["\']|_next/static',
    "nuxt": r"__NUXT__|_nuxt/",
    "react": r"react-dom|data-reactroot|__REACT",
    "angular": r"ng-version|\[ng-|ng-app=",
    "vue": r"__VUE__|data-v-[0-9a-f]{6,}|/vue\.js",
    "wordpress": r"wp-content|wp-json",
    # Content-shape signals (used for capability + soft directory/manufacturer read)
    "json_ld_product": r'"@type"\s*:\s*"Product"',
    "json_ld_itemlist": r'"@type"\s*:\s*"ItemList"',
    # LocalBusiness specifically — NOT Organization, which is extremely common
    # on any corporate/manufacturer site marking up its own company info and
    # is not evidence of "this page lists many businesses" (verified live:
    # conflating the two misclassified siemens.com as a directory).
    "json_ld_local_business": r'"@type"\s*:\s*"LocalBusiness"',
    "embedded_state": r"window\.__[A-Za-z_]+__\s*=|__APOLLO_STATE__|__INITIAL_STATE__",
    "hreflang_locale_grid": r'hreflang=["\'][a-z]{2}-[A-Za-z]{2}["\']',
}

_COMPILED = {name: re.compile(pat, re.I) for name, pat in _PATTERNS.items()}


@dataclass(frozen=True)
class TechSignals:
    flags: dict[str, bool] = field(default_factory=dict)
    hreflang_count: int = 0
    local_business_count: int = 0
    anchor_count: int = 0

    def __getattr__(self, name: str) -> bool:
        # lets callers write signals.magento instead of signals.flags["magento"]
        try:
            return self.flags[name]
        except KeyError as e:
            raise AttributeError(name) from e


def detect_signals(html: str) -> TechSignals:
    flags = {name: bool(pat.search(html)) for name, pat in _COMPILED.items()}
    hreflang_count = len(_COMPILED["hreflang_locale_grid"].findall(html))
    local_business_count = len(_COMPILED["json_ld_local_business"].findall(html))
    anchor_count = len(re.findall(r"<a[\s>]", html, re.I))
    return TechSignals(
        flags=flags,
        hreflang_count=hreflang_count,
        local_business_count=local_business_count,
        anchor_count=anchor_count,
    )
