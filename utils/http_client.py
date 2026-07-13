"""Shared async HTTP client for HTTP-first extraction.

One pooled httpx.AsyncClient, reused across a whole scrape request (not
created per-item). Bounded concurrency, conservative retry for transient
failures only, real browser-shaped headers. TLS verification stays on by
default — a server with an incomplete certificate chain (seen live on
industrybuying.com) is a named Playwright-fallback reason, not something
worth silently disabling verification for.
"""

import asyncio
import logging
import ssl
from urllib.parse import urlparse

import httpx

from config import settings
from resilience.challenge_detection import ChallengeType, classify as classify_challenge
from resilience.proxy_manager import AdaptiveProxyManager, default_provider
from utils import metrics

logger = logging.getLogger("http-client")

# Process-wide — mirrors the shared-client singleton pattern below.
# default_provider() (see resilience/proxy_manager.py) checks BRIGHTDATA_*/
# OXYLABS_*/SMARTPROXY_*/DATAIMPULSE_* env vars and pools whichever vendors
# are actually configured — zero code changes to activate a real provider,
# just set credentials. With nothing set (this environment, today), it's
# DirectOnlyProvider: `decide()` always reports no_proxy_available for a
# blocked request. Wired into the real fetch path (not just unit-tested
# against a mock) so the classify->decide flow runs on live traffic and the
# honest "we'd want a proxy here but don't have one" is visible in production
# metrics, not just in a test file.
_proxy_manager = AdaptiveProxyManager(provider=default_provider())

# Bounded so we don't hammer a single browser-shaped identity into many
# domains at once; per-domain limiting happens one layer up (Semaphore per host).
_DEFAULT_TIMEOUT = httpx.Timeout(connect=5.0, read=8.0, write=5.0, pool=5.0)

_client: httpx.AsyncClient | None = None
_client_lock = asyncio.Lock()

TRANSIENT_STATUS = {429, 502, 503, 504}


async def get_client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        async with _client_lock:
            if _client is None:
                # Use the OS certificate store rather than httpx's bundled certifi list.
                # Verified live: some legitimate sites fail httpx's default verification
                # here with CERTIFICATE_VERIFY_FAILED while the OS store (and Chromium,
                # which is why Playwright never saw this) accepts them fine. This is a
                # trust-store gap, not a reason to weaken verification — same security
                # posture, correct root of trust.
                ssl_ctx = ssl.create_default_context()
                _client = httpx.AsyncClient(
                    headers={
                        "User-Agent": settings.USER_AGENT,
                        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                        "Accept-Language": "en-IN,en;q=0.9,hi;q=0.8",
                        # Compression is httpx's default behavior (gzip/deflate
                        # sent and auto-decoded) — not overridden here, listed
                        # explicitly so it's not mistaken for an oversight.
                    },
                    follow_redirects=True,
                    timeout=_DEFAULT_TIMEOUT,
                    # http2=True requires the `h2` package (installed this sprint).
                    # Multiplexes multiple requests over one TCP connection where
                    # the server supports it — fewer handshakes under concurrency.
                    http2=True,
                    limits=httpx.Limits(max_connections=50, max_keepalive_connections=20),
                    verify=ssl_ctx,
                )
    return _client


async def close_client() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


class FetchResult:
    __slots__ = ("html", "status", "url", "fail_reason", "challenge_type", "retry_count")

    def __init__(
        self, html: str | None, status: int | None, url: str, fail_reason: str | None,
        challenge_type: ChallengeType = ChallengeType.NONE, retry_count: int = 0,
    ):
        self.html = html
        self.status = status
        self.url = url
        self.fail_reason = fail_reason
        self.challenge_type = challenge_type
        self.retry_count = retry_count

    @property
    def ok(self) -> bool:
        return self.html is not None and self.status is not None and self.status < 400


def _consult_proxy_manager(domain: str, challenge_type: ChallengeType) -> None:
    """Called once a response has been classified as blocked. Runs the real
    decide()/record_result() flow on live traffic — with DirectOnlyProvider
    (the only provider wired in) this always resolves to "no_proxy_available",
    which is the honest, correct answer in an environment with no proxy
    credentials, not a bug to silence.
    """
    decision = _proxy_manager.decide(domain, challenge_type)
    metrics.incr(f"proxy_decision:{decision.reason}")
    _proxy_manager.record_result(domain, decision.endpoint, success=False)
    if decision.use_proxy:
        # Real credentials would retry through decision.endpoint here. None
        # exist in this environment — see resilience/proxy_manager.py.
        logger.info(f"[PROXY] Would retry {domain} via {decision.endpoint.proxy_type.value} (reason={decision.reason}) — no provider configured")


async def fetch(url: str, retries: int = 1) -> FetchResult:
    """GET a URL with one conservative retry on transient failures only.

    Never retries on 4xx (won't change), TLS errors, or DNS failures —
    those go straight to Playwright fallback. Every response (including
    "successful" 200s) is run through challenge_detection so a soft-block
    dressed up as success — verified live: justdial.com's 14-byte 200 —
    doesn't get reported as ok=True.
    """
    client = await get_client()
    metrics.incr("http_attempts")
    domain = urlparse(url).netloc

    for attempt in range(retries + 1):
        try:
            resp = await client.get(url)
            if resp.status_code in TRANSIENT_STATUS and attempt < retries:
                await asyncio.sleep(0.3 * (attempt + 1))
                continue
            verdict = classify_challenge(resp.status_code, dict(resp.headers), resp.text)
            if resp.status_code >= 400:
                metrics.incr("http_failures")
                if verdict.blocked:
                    metrics.incr(f"challenge_type:{verdict.challenge_type.value}")
                    _consult_proxy_manager(domain, verdict.challenge_type)
                return FetchResult(None, resp.status_code, url, f"http_{resp.status_code}", verdict.challenge_type, attempt)
            if verdict.blocked:
                # A "successful" status code that's actually a challenge/soft
                # block — report it as not-ok with the real reason, not as a
                # false success that later extraction stages have to discover
                # is empty.
                metrics.incr("http_failures")
                metrics.incr(f"challenge_type:{verdict.challenge_type.value}")
                _consult_proxy_manager(domain, verdict.challenge_type)
                return FetchResult(None, resp.status_code, url, f"challenge:{verdict.challenge_type.value}", verdict.challenge_type, attempt)
            metrics.incr("http_successes")
            if attempt > 0:
                metrics.incr("http_retries_succeeded", attempt)
            _proxy_manager.record_result(domain, None, success=True)
            return FetchResult(resp.text, resp.status_code, url, None, ChallengeType.NONE, attempt)
        except httpx.ConnectError as e:
            reason = "tls_verification_failed" if "CERTIFICATE_VERIFY_FAILED" in str(e) else "connect_failed"
            metrics.incr("http_failures")
            return FetchResult(None, None, url, reason, ChallengeType.NONE, attempt)
        except httpx.TimeoutException:
            if attempt < retries:
                await asyncio.sleep(0.3 * (attempt + 1))
                continue
            metrics.incr("http_failures")
            return FetchResult(None, None, url, "timeout", ChallengeType.NONE, attempt)
        except httpx.HTTPError as e:
            metrics.incr("http_failures")
            return FetchResult(None, None, url, f"http_error:{type(e).__name__}", ChallengeType.NONE, attempt)

    metrics.incr("http_failures")
    return FetchResult(None, None, url, "exhausted_retries", ChallengeType.NONE, retries)
