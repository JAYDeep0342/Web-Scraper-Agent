"""UniversalDiscoveryEngine — the plugin registry and dispatch loop.

Given one already-fetched HTML page, runs: technical signal detection ->
platform classification -> ordered strategy plugins, stopping at the first one
that both applies AND returns links. This *is* the "no giant if/else chain"
requirement: adding a platform means adding a strategy class and appending it
to `_DEFAULT_STRATEGIES`, never touching this dispatch loop.

Deliberately does not know about Playwright/browsers at all — a browser is not
a strategy in this registry, it's what the caller (UniversalAgent) reaches for
when `DiscoveryResult.sufficient` comes back False. That keeps this engine
pure/synchronous/side-effect-free, which is what makes it cheap to unit-test
and safe to run inside a process-pool worker.
"""
from discovery.context import DiscoveryContext
from discovery.platform import classify
from discovery.result import DiscoveryResult
from discovery.signals import detect_signals
from discovery.strategies.base import DiscoveryStrategy
from discovery.strategies.embedded_json import EmbeddedJsonStrategy
from discovery.strategies.html_mining import GenericHtmlAnchorStrategy, PlatformHtmlMiningStrategy
from discovery.strategies.jsonld import JsonLdItemListStrategy

# Ordered by specificity/cost, not alphabetically: a platform-specific CSS
# selector is cheap and precise, so it goes first. JSON-LD and embedded-state
# are both cheap and precise when they apply. The generic anchor heuristic is
# the least precise (verified live: it over-collects on unfamiliar themes,
# see the sprint-1 Allbirds finding) so it's the last-resort HTTP strategy,
# tried only when nothing more specific found anything.
_DEFAULT_STRATEGIES: list[DiscoveryStrategy] = [
    PlatformHtmlMiningStrategy(),
    JsonLdItemListStrategy(),
    EmbeddedJsonStrategy(),
    GenericHtmlAnchorStrategy(),
]


class UniversalDiscoveryEngine:
    def __init__(self, strategies: list[DiscoveryStrategy] | None = None):
        self.strategies = strategies if strategies is not None else list(_DEFAULT_STRATEGIES)

    def discover(self, html: str, url: str, hint_strategy: str | None = None) -> DiscoveryResult:
        """`hint_strategy` — smart-cache optimization: if a prior request to
        this domain already established which strategy wins, try it first
        instead of re-running the full ordered trial (e.g. a site whose
        platform-specific selectors never match falls through to
        `generic_html` every time — verified live on eshop.se.com in sprint 2
        — so a repeat request can skip straight there)."""
        signals = detect_signals(html)
        platform = classify(signals)
        ctx = DiscoveryContext(url=url, html=html, signals=signals, platform=platform)

        ordered = self.strategies
        if hint_strategy:
            hinted = [s for s in self.strategies if s.name == hint_strategy]
            rest = [s for s in self.strategies if s.name != hint_strategy]
            ordered = hinted + rest

        for strategy in ordered:
            if not strategy.applies(ctx):
                continue
            links = strategy.discover(ctx)
            if links:
                return DiscoveryResult(platform=platform, strategy=strategy.name, links=links, sufficient=True)

        return DiscoveryResult(platform=platform, strategy=None, links=[], sufficient=False)


default_engine = UniversalDiscoveryEngine()


def discover(html: str, url: str, hint_strategy: str | None = None) -> DiscoveryResult:
    """Module-level wrapper around `default_engine.discover` — a plain function
    (not a bound method on a mutable singleton) so it pickles cleanly when
    handed to a ProcessPoolExecutor, same calling convention as the rest of the
    CPU-bound parse work in agents/universal_agent.py."""
    return default_engine.discover(html, url, hint_strategy=hint_strategy)
