"""Per-domain smart cache — avoid repeating expensive work we've already done
for a domain we've seen before.

Two things are cached, both cheap to store and expensive to redo:

1. Platform + which discovery strategy actually worked. Re-running signal
   detection and trying 4 strategies in order on every single request to a
   domain we've already characterized is wasted CPU — verified live, the
   platform_html/generic_html mining itself costs real milliseconds per call
   (sprint-1 finding: BeautifulSoup/lxml parsing is ~800ms-1.2s on a large
   page). A repeat request to the same domain should try last time's winning
   strategy first.

2. "This domain's detail pages always need the browser." Sprint-2 benchmark
   evidence: siemens.com and industrybuying.com needed the Playwright fallback
   for 11/11 discovered candidates — every one of those started with a wasted
   HTTP GET + parse attempt that was always going to fail. Once a domain's
   HTTP-detail failure rate crosses a threshold, skip straight to the browser
   for that domain instead of paying for the doomed HTTP attempt first.

In-process, TTL-based, no external dependency — this is a single scraper
process's working memory, not a distributed cache. Sized and expired so it
can't grow unbounded across a long-running server's lifetime.
"""
import time
from dataclasses import dataclass, field
from urllib.parse import urlparse

_DEFAULT_TTL = 3600.0  # 1 hour — long enough to help a burst of requests to
                       # the same domain, short enough that a site redesign
                       # doesn't stick around stale forever.
_HTTP_DETAIL_SAMPLE_SIZE = 5     # don't judge a domain's HTTP-detail success
_HTTP_DETAIL_ALWAYS_BROWSER_RATE = 0.8  # rate off just 1-2 data points
_MAX_DOMAINS = 500  # simple bound so a long-running process can't leak memory
_REVALIDATION_INTERVAL = 10  # every Nth skip, let one real HTTP attempt through
                              # to self-heal a "poisoned" domain (Task 6, sprint 4)


def domain_of(url: str) -> str:
    return urlparse(url).netloc.lower()


@dataclass
class _DomainRecord:
    platform: str | None = None
    winning_discovery_strategy: str | None = None
    updated_at: float = field(default_factory=time.monotonic)
    http_detail_attempts: int = 0
    http_detail_failures: int = 0
    skips_since_probe: int = 0

    def expired(self, ttl: float, now: float) -> bool:
        return (now - self.updated_at) > ttl

    @property
    def http_detail_failure_rate(self) -> float:
        if self.http_detail_attempts == 0:
            return 0.0
        return self.http_detail_failures / self.http_detail_attempts

    @property
    def always_needs_browser_for_detail(self) -> bool:
        return (
            self.http_detail_attempts >= _HTTP_DETAIL_SAMPLE_SIZE
            and self.http_detail_failure_rate >= _HTTP_DETAIL_ALWAYS_BROWSER_RATE
        )


class DomainCache:
    def __init__(self, ttl_seconds: float = _DEFAULT_TTL, max_domains: int = _MAX_DOMAINS):
        self.ttl = ttl_seconds
        self.max_domains = max_domains
        self._records: dict[str, _DomainRecord] = {}

    def _get_or_create(self, domain: str) -> _DomainRecord:
        now = time.monotonic()
        rec = self._records.get(domain)
        if rec is None or rec.expired(self.ttl, now):
            if len(self._records) >= self.max_domains:
                # evict the oldest entry — simple, bounded, good enough for an
                # in-process cache that's meant to help hot domains, not be a
                # perfect LRU.
                oldest = min(self._records.items(), key=lambda kv: kv[1].updated_at, default=(None, None))
                if oldest[0] is not None:
                    del self._records[oldest[0]]
            rec = _DomainRecord()
            self._records[domain] = rec
        return rec

    # -- discovery hints -----------------------------------------------

    def get_discovery_hint(self, url: str) -> tuple[str | None, str | None]:
        """Returns (platform, winning_strategy) if we've seen this domain
        recently, else (None, None)."""
        domain = domain_of(url)
        now = time.monotonic()
        rec = self._records.get(domain)
        if rec is None or rec.expired(self.ttl, now):
            return None, None
        return rec.platform, rec.winning_discovery_strategy

    def record_discovery(self, url: str, platform: str, strategy: str | None) -> None:
        domain = domain_of(url)
        rec = self._get_or_create(domain)
        rec.platform = platform
        rec.winning_discovery_strategy = strategy
        rec.updated_at = time.monotonic()

    # -- HTTP-detail learned behavior ------------------------------------

    def record_http_detail_result(self, url: str, http_sufficient: bool) -> None:
        domain = domain_of(url)
        rec = self._get_or_create(domain)
        rec.http_detail_attempts += 1
        if not http_sufficient:
            rec.http_detail_failures += 1
        rec.updated_at = time.monotonic()

    def should_skip_http_for_detail(self, url: str) -> bool:
        """Sprint-4 fix (Task 6): a "learned always needs browser" domain must
        never be a *permanent* sentence. Beyond the existing TTL expiry, every
        `_REVALIDATION_INTERVAL`th consultation lets one real HTTP attempt
        through even while "poisoned" — if the domain recovered (or the
        original signal was itself a false positive, as Cloudflare-CDN
        passthrough was this sprint), that attempt's real outcome feeds back
        into the same failure-rate calculation and can un-poison the domain
        without waiting out the full TTL.
        """
        domain = domain_of(url)
        now = time.monotonic()
        rec = self._records.get(domain)
        if rec is None or rec.expired(self.ttl, now):
            return False
        if not rec.always_needs_browser_for_detail:
            return False
        rec.skips_since_probe += 1
        if rec.skips_since_probe >= _REVALIDATION_INTERVAL:
            rec.skips_since_probe = 0
            return False
        return True

    def stats(self) -> dict:
        return {
            "domains_cached": len(self._records),
            "domains_learned_always_browser": sum(
                1 for r in self._records.values() if r.always_needs_browser_for_detail
            ),
        }


# Process-wide singleton — mirrors utils/http_client.py's shared-client
# pattern: one cache for the process's lifetime, not per-request.
default_cache = DomainCache()
