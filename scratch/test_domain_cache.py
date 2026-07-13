"""Correctness test for resilience/domain_cache.py — proves the two learned
behaviors actually kick in, not just that the code compiles.
"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from resilience.domain_cache import DomainCache


def check(label, cond):
    status = "PASS" if cond else "FAIL"
    print(f"[{status}] {label}")
    assert cond, label


def main():
    c = DomainCache()

    # 1. Discovery hint: unknown domain -> no hint.
    p, s = c.get_discovery_hint("https://new-site.example/cat")
    check("Unknown domain has no discovery hint", p is None and s is None)

    # 2. After recording, the hint is retrievable for a DIFFERENT url on the same domain.
    c.record_discovery("https://new-site.example/cat/a", "woocommerce", "generic_html")
    p2, s2 = c.get_discovery_hint("https://new-site.example/cat/b")
    check("Discovery hint applies domain-wide, not just the exact URL", p2 == "woocommerce" and s2 == "generic_html")

    # 3. HTTP-detail learning: not enough samples yet -> don't skip.
    for _ in range(4):
        c.record_http_detail_result("https://spa-site.example/product/1", http_sufficient=False)
    check("Fewer than 5 samples -> don't skip HTTP yet", not c.should_skip_http_for_detail("https://spa-site.example/product/2"))

    # 4. 5th failure crosses the threshold -> learn to skip HTTP for this domain.
    c.record_http_detail_result("https://spa-site.example/product/5", http_sufficient=False)
    check("5/5 failures -> learned to always skip HTTP for this domain", c.should_skip_http_for_detail("https://spa-site.example/product/99"))

    # 5. A domain with a healthy mixed success rate should NOT be flagged.
    c2 = DomainCache()
    for i in range(10):
        c2.record_http_detail_result(f"https://healthy-site.example/p/{i}", http_sufficient=(i % 2 == 0))
    check("50% HTTP success rate -> never skip HTTP", not c2.should_skip_http_for_detail("https://healthy-site.example/p/new"))

    print("\nAll domain-cache checks passed.")


if __name__ == "__main__":
    main()
