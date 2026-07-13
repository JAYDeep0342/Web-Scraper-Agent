"""schema.org JSON-LD ItemList — platform-independent by design (any CMS can
emit it). Reuses agents/http_discovery's miner, which already filters entries
to product-shaped URLs (a real bug found live: some sites emit ItemList for
nav menus, not just product grids — see the Allbirds finding in the perf
report from the previous sprint).
"""
from bs4 import BeautifulSoup

from agents import http_discovery as hd
from discovery.context import DiscoveryContext
from discovery.strategies.base import DiscoveryStrategy


class JsonLdItemListStrategy(DiscoveryStrategy):
    name = "jsonld_itemlist"

    def applies(self, ctx: DiscoveryContext) -> bool:
        return ctx.signals.flags.get("json_ld_itemlist", False)

    def discover(self, ctx: DiscoveryContext) -> list[str]:
        soup = BeautifulSoup(ctx.html, "lxml")
        return hd._mine_jsonld_itemlist(soup, ctx.url)
