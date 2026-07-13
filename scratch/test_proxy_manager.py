"""No real proxy infrastructure exists in this environment, so this is the
verification for resilience/proxy_manager.py: a mock provider with fake
endpoints, proving the actual decision logic (direct-first, scoring, cooldown,
circuit breaker, sticky sessions) behaves correctly. Not a live-traffic test —
a correctness test of code that would matter the moment real credentials
exist.
"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from resilience.proxy_manager import AdaptiveProxyManager, ProxyProvider, ProxyEndpoint, ProxyType
from resilience.challenge_detection import ChallengeType


class MockProvider(ProxyProvider):
    def __init__(self, endpoints):
        self._endpoints = endpoints

    def get_endpoints(self):
        return self._endpoints


def check(label, cond):
    status = "PASS" if cond else "FAIL"
    print(f"[{status}] {label}")
    assert cond, label


def main():
    # 1. DirectOnlyProvider (the real default in this environment) never offers a proxy.
    from resilience.proxy_manager import DirectOnlyProvider
    mgr0 = AdaptiveProxyManager(provider=DirectOnlyProvider())
    d0 = mgr0.decide("example.com", ChallengeType.CLOUDFLARE)
    check("DirectOnlyProvider -> no proxy offered even for a real challenge", not d0.use_proxy and d0.reason == "no_proxy_available")

    # 2. With endpoints available, a matching challenge type gets a proxy.
    endpoints = [
        ProxyEndpoint("http://res1:1", ProxyType.RESIDENTIAL, supports_sticky=True),
        ProxyEndpoint("http://dc1:1", ProxyType.DATACENTER),
    ]
    mgr = AdaptiveProxyManager(provider=MockProvider(endpoints))
    d1 = mgr.decide("shop.example", ChallengeType.PERIMETERX)  # only RESIDENTIAL is preferred for PerimeterX
    check("PerimeterX challenge -> picks the residential endpoint, not datacenter", d1.use_proxy and d1.endpoint.proxy_type == ProxyType.RESIDENTIAL)

    # 3. Sticky session reuse — same domain, second call reuses the same endpoint.
    d2 = mgr.decide("shop.example", ChallengeType.PERIMETERX)
    check("Sticky session reused on second decide() for the same domain", d2.endpoint.key == d1.endpoint.key and d2.reason == "sticky_session_reuse")

    # 4. Cooldown after consecutive failures — 3 failures should cool the proxy down.
    for _ in range(3):
        mgr.record_result("shop.example", d1.endpoint, success=False)
    d3 = mgr.decide("shop.example", ChallengeType.PERIMETERX)
    check("Endpoint in cooldown after 3 consecutive failures -> not reused", d3.endpoint is None or d3.endpoint.key != d1.endpoint.key)

    # 5. Circuit breaker — a domain that keeps failing regardless of proxy should open its circuit.
    mgr2 = AdaptiveProxyManager(provider=MockProvider(endpoints))
    for _ in range(5):
        mgr2.record_result("hostile.example", None, success=False)
    d4 = mgr2.decide("hostile.example", ChallengeType.CLOUDFLARE)
    check("Domain circuit opens after 5 consecutive failures -> skip, don't hammer", not d4.use_proxy and d4.reason == "circuit_open_skip_domain")

    # 6. Score-based selection — a proxy with a better score wins between two candidates of the same type.
    mgr3 = AdaptiveProxyManager(provider=MockProvider([
        ProxyEndpoint("http://res-a:1", ProxyType.RESIDENTIAL),
        ProxyEndpoint("http://res-b:1", ProxyType.RESIDENTIAL),
    ]))
    # degrade res-a's score with a couple of failures, but not enough to cool it down
    ep_a = ProxyEndpoint("http://res-a:1", ProxyType.RESIDENTIAL)
    mgr3.record_result("x.example", ep_a, success=False)
    d5 = mgr3.decide("x.example", ChallengeType.SOFT_BLOCK, prefer_sticky=False)
    check("Higher-scored proxy chosen when candidates tie on type", d5.endpoint.key != ep_a.key)

    print("\nAll proxy-manager decision-logic checks passed.")


if __name__ == "__main__":
    main()
