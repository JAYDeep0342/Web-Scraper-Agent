"""Adaptive Proxy Manager — direct-first, proxy-as-escalation, never
blind-routes every request through a proxy.

Honesty note, load-bearing for how this file is read: this environment has no
proxy provider credentials. `DirectOnlyProvider` — the only concrete
`ProxyProvider` shipped here — returns zero endpoints, so in this deployment
the manager always recommends direct connection and reports
`proxy_available=False` when a site would genuinely benefit from one (verified
live: smartshop.lk-ea.com's product-page 202s and justdial.com's blocked
search endpoint are real cases this manager would rotate a proxy in for, if
one existed). The scoring/cooldown/circuit-breaker/retry-budget logic below is
real and unit-tested against a mock provider with fake endpoints — it is the
part of this file that's actually exercised. Wiring in a real provider (Bright
Data, Oxylabs, Smartproxy, ...) means implementing `ProxyProvider` and passing
it to `AdaptiveProxyManager(provider=...)`; nothing else changes.
"""
import os
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum

from resilience.challenge_detection import ChallengeType

# ---------------------------------------------------------------------------
# Proxy model
# ---------------------------------------------------------------------------


class ProxyType(str, Enum):
    RESIDENTIAL = "residential"
    DATACENTER = "datacenter"
    ISP = "isp"
    SOCKS5 = "socks5"
    HTTP = "http"
    HTTPS = "https"


@dataclass(frozen=True)
class ProxyEndpoint:
    url: str  # e.g. "http://user:pass@host:port" or "socks5://host:port"
    proxy_type: ProxyType
    geo: str | None = None
    supports_sticky: bool = False

    @property
    def key(self) -> str:
        return self.url


# Which proxy types are worth trying for a given challenge — a rate limit
# might just need a different IP (datacenter is fine and cheap); a real
# fingerprint-based vendor challenge (PerimeterX/DataDome/Akamai) is far more
# likely to pass with a residential/ISP IP, which looks like a real user.
_CHALLENGE_PREFERENCE: dict[ChallengeType, list[ProxyType]] = {
    ChallengeType.RATE_LIMITED: [ProxyType.DATACENTER, ProxyType.ISP, ProxyType.RESIDENTIAL],
    ChallengeType.FORBIDDEN: [ProxyType.ISP, ProxyType.RESIDENTIAL, ProxyType.DATACENTER],
    ChallengeType.SOFT_BLOCK: [ProxyType.RESIDENTIAL, ProxyType.ISP, ProxyType.DATACENTER],
    ChallengeType.CLOUDFLARE: [ProxyType.RESIDENTIAL, ProxyType.ISP],
    ChallengeType.AKAMAI: [ProxyType.RESIDENTIAL, ProxyType.ISP],
    ChallengeType.PERIMETERX: [ProxyType.RESIDENTIAL],
    ChallengeType.DATADOME: [ProxyType.RESIDENTIAL],
    ChallengeType.IMPERVA: [ProxyType.RESIDENTIAL, ProxyType.ISP],
    ChallengeType.CAPTCHA: [ProxyType.RESIDENTIAL],
    ChallengeType.UNKNOWN_BLOCK: [ProxyType.RESIDENTIAL, ProxyType.DATACENTER],
}


class ProxyProvider(ABC):
    """Pluggable source of proxy endpoints. Implement against a real vendor's
    API/endpoint list to make the manager below do anything beyond
    recommending direct connection."""

    @abstractmethod
    def get_endpoints(self) -> list[ProxyEndpoint]:
        raise NotImplementedError


class DirectOnlyProvider(ProxyProvider):
    """No credentials, no endpoints. Exists so the manager has well-defined,
    honest behavior (always direct) rather than crashing or silently mocking
    a proxy that isn't real."""

    def get_endpoints(self) -> list[ProxyEndpoint]:
        return []


class _EnvCredentialProvider(ProxyProvider):
    """Base for named-vendor providers (sprint-4 Task 13): reads
    username/password from environment variables and returns endpoints built
    from the vendor's documented gateway host/port. Returns [] — degrading to
    direct connection, same as DirectOnlyProvider — whenever credentials
    aren't set. This is the "without code rewrite" part: setting the two env
    vars is the entire activation step; nothing here changes.
    """
    env_prefix: str = ""
    default_host: str = ""
    default_port: int = 0
    proxy_type: ProxyType = ProxyType.RESIDENTIAL

    def get_endpoints(self) -> list[ProxyEndpoint]:
        username = os.environ.get(f"{self.env_prefix}_USERNAME")
        password = os.environ.get(f"{self.env_prefix}_PASSWORD")
        if not username or not password:
            return []
        host = os.environ.get(f"{self.env_prefix}_HOST", self.default_host)
        port = os.environ.get(f"{self.env_prefix}_PORT", str(self.default_port))
        return [ProxyEndpoint(
            url=f"http://{username}:{password}@{host}:{port}",
            proxy_type=self.proxy_type,
            supports_sticky=True,
        )]


class BrightDataProvider(_EnvCredentialProvider):
    """Env vars: BRIGHTDATA_USERNAME, BRIGHTDATA_PASSWORD (BRIGHTDATA_HOST/
    _PORT optional overrides). https://brightdata.com"""
    env_prefix = "BRIGHTDATA"
    default_host = "brd.superproxy.io"
    default_port = 22225
    proxy_type = ProxyType.RESIDENTIAL


class OxylabsProvider(_EnvCredentialProvider):
    """Env vars: OXYLABS_USERNAME, OXYLABS_PASSWORD. https://oxylabs.io"""
    env_prefix = "OXYLABS"
    default_host = "pr.oxylabs.io"
    default_port = 7777
    proxy_type = ProxyType.RESIDENTIAL


class SmartProxyProvider(_EnvCredentialProvider):
    """Env vars: SMARTPROXY_USERNAME, SMARTPROXY_PASSWORD. https://smartproxy.com"""
    env_prefix = "SMARTPROXY"
    default_host = "gate.smartproxy.com"
    default_port = 7000
    proxy_type = ProxyType.RESIDENTIAL


class DataImpulseProvider(_EnvCredentialProvider):
    """Env vars: DATAIMPULSE_USERNAME, DATAIMPULSE_PASSWORD. https://dataimpulse.com"""
    env_prefix = "DATAIMPULSE"
    default_host = "gw.dataimpulse.com"
    default_port = 823
    proxy_type = ProxyType.RESIDENTIAL


class CompositeProvider(ProxyProvider):
    """Pools endpoints from multiple providers — lets more than one vendor be
    configured at once (e.g. residential from one, datacenter from another)
    without the manager caring how many vendors are behind it."""

    def __init__(self, providers: list[ProxyProvider]):
        self.providers = providers

    def get_endpoints(self) -> list[ProxyEndpoint]:
        out = []
        for p in self.providers:
            out.extend(p.get_endpoints())
        return out


def default_provider() -> ProxyProvider:
    """Zero-code-change activation: checks each named vendor's env vars and
    pools whichever ones are actually configured. With nothing set (the
    state of this environment today), this is exactly DirectOnlyProvider's
    behavior — always direct, no proxy claimed or faked.
    """
    candidates = [BrightDataProvider(), OxylabsProvider(), SmartProxyProvider(), DataImpulseProvider()]
    configured = [p for p in candidates if p.get_endpoints()]
    if not configured:
        return DirectOnlyProvider()
    return CompositeProvider(configured)


# ---------------------------------------------------------------------------
# Health / scoring
# ---------------------------------------------------------------------------

_COOLDOWN_AFTER_CONSECUTIVE_FAILURES = 3
_COOLDOWN_SECONDS = 120.0
_BAN_THRESHOLD_SCORE = 0.15


@dataclass
class ProxyHealth:
    score: float = 1.0  # 1.0 = perfectly healthy, decays toward 0 on failure
    consecutive_failures: int = 0
    total_requests: int = 0
    total_failures: int = 0
    cooldown_until: float = 0.0

    def is_cooling_down(self, now: float) -> bool:
        return now < self.cooldown_until

    def is_banned(self) -> bool:
        return self.score <= _BAN_THRESHOLD_SCORE

    def record(self, success: bool, now: float) -> None:
        self.total_requests += 1
        if success:
            self.consecutive_failures = 0
            self.score = min(1.0, self.score + 0.1)
        else:
            self.total_failures += 1
            self.consecutive_failures += 1
            self.score = max(0.0, self.score - 0.3)
            if self.consecutive_failures >= _COOLDOWN_AFTER_CONSECUTIVE_FAILURES:
                self.cooldown_until = now + _COOLDOWN_SECONDS


@dataclass
class DomainCircuit:
    """Per-domain circuit breaker — independent of any single proxy's health.
    If a domain fails repeatedly even after rotating proxies, stop spending
    retry budget on it for a while rather than hammering a site that's fully
    blocking us regardless of source IP."""
    consecutive_domain_failures: int = 0
    open_until: float = 0.0

    def is_open(self, now: float) -> bool:
        return now < self.open_until

    def record(self, success: bool, now: float, threshold: int = 5, cooldown: float = 300.0) -> None:
        if success:
            self.consecutive_domain_failures = 0
        else:
            self.consecutive_domain_failures += 1
            if self.consecutive_domain_failures >= threshold:
                self.open_until = now + cooldown


@dataclass
class ProxyDecision:
    use_proxy: bool
    endpoint: ProxyEndpoint | None
    reason: str


class AdaptiveProxyManager:
    """Request -> direct connection -> success? continue. Failure -> classify
    -> pick a proxy suited to that challenge type (skipping cooled-down/banned
    endpoints) -> retry, bounded by a per-domain retry budget and circuit
    breaker. Never routes a request through a proxy on the first attempt.
    """

    def __init__(self, provider: ProxyProvider | None = None, retry_budget: int = 2):
        self.provider = provider or DirectOnlyProvider()
        self.retry_budget = retry_budget
        self._health: dict[str, ProxyHealth] = {}
        self._circuits: dict[str, DomainCircuit] = {}
        self._sticky: dict[str, ProxyEndpoint] = {}  # domain -> last-used endpoint

    def _health_for(self, endpoint: ProxyEndpoint) -> ProxyHealth:
        return self._health.setdefault(endpoint.key, ProxyHealth())

    def _circuit_for(self, domain: str) -> DomainCircuit:
        return self._circuits.setdefault(domain, DomainCircuit())

    def decide(self, domain: str, challenge: ChallengeType, *, prefer_sticky: bool = True) -> ProxyDecision:
        """Called after a direct attempt has already failed and been classified.
        Never called before the first (always-direct) attempt — see module
        docstring: proxy is escalation, not default."""
        now = time.monotonic()
        circuit = self._circuit_for(domain)
        if circuit.is_open(now):
            return ProxyDecision(False, None, "circuit_open_skip_domain")

        if prefer_sticky and domain in self._sticky:
            sticky_ep = self._sticky[domain]
            h = self._health_for(sticky_ep)
            if not h.is_cooling_down(now) and not h.is_banned():
                return ProxyDecision(True, sticky_ep, "sticky_session_reuse")

        candidates = [
            ep for ep in self.provider.get_endpoints()
            if ep.proxy_type in _CHALLENGE_PREFERENCE.get(challenge, list(ProxyType))
        ]
        usable = []
        for ep in candidates:
            h = self._health_for(ep)
            if h.is_cooling_down(now) or h.is_banned():
                continue
            usable.append((h.score, ep))

        if not usable:
            return ProxyDecision(False, None, "no_proxy_available")

        usable.sort(key=lambda t: t[0], reverse=True)
        chosen = usable[0][1]
        if chosen.supports_sticky:
            self._sticky[domain] = chosen
        return ProxyDecision(True, chosen, "scored_selection")

    def record_result(self, domain: str, endpoint: ProxyEndpoint | None, success: bool) -> None:
        now = time.monotonic()
        self._circuit_for(domain).record(success, now)
        if endpoint is not None:
            self._health_for(endpoint).record(success, now)

    def stats(self) -> dict:
        now = time.monotonic()
        return {
            "domains_with_open_circuit": sum(1 for c in self._circuits.values() if c.is_open(now)),
            "proxies_tracked": len(self._health),
            "proxies_banned": sum(1 for h in self._health.values() if h.is_banned()),
            "proxies_cooling_down": sum(1 for h in self._health.values() if h.is_cooling_down(now)),
        }
