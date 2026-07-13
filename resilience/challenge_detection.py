"""Challenge/anti-bot detection — classifies a completed HTTP response into
*why* it isn't usable, so the caller can pick a different strategy instead of
blindly retrying the same request the same way.

SPRINT-4 REGRESSION FIX: the original version of this module matched on the
bare presence of `cf-ray` / `server: cloudflare` headers as evidence of an
active challenge. That's wrong — Cloudflare is a CDN/WAF used by a huge slice
of the web, and it stamps `cf-ray` on every response it proxies, blocked or
not. Verified live: eleczo.com and industrybuying.com — two of this project's
most-used, most reliable HTTP-friendly reference sites — both sit behind
Cloudflare and return perfectly normal 200s with real content on every
request. Treating that header as a block misclassified 100% of requests to
those sites as "challenged," which is what produced the 461-second regression
this sprint exists to fix (11/11 http_attempts flagged as
`challenge:cloudflare`, forcing every item into browser fallback).

The fix: a CDN header alone is never evidence of blocking. Real evidence is
either (a) genuine challenge-page body content ("Just a moment...",
"cf-browser-verification", the `__cf_chl_rt_tk` challenge-run token — text
that only appears on an actual interstitial, not a normal page), or (b) a
suspicious status code (403/503) *combined with* the vendor's header, since
Cloudflare only serves 503 for a real person while a challenge resolves, not
for content it's happily passing through. Same evidence-based bar applied to
every other vendor below, not just Cloudflare, since bare CDN/script-mention
matching had the identical failure mode for all of them, even though only
Cloudflare was directly proven live.

The soft-block checks (HTTP 202 on smartshop.lk-ea.com's product pages; a
14-byte empty `<HTML></HTML>` body with a real 200 status on justdial.com's
search endpoint) are unaffected by this fix — those were never header-based.
"""
import re
from dataclasses import dataclass
from enum import Enum


class ChallengeType(str, Enum):
    NONE = "none"
    CLOUDFLARE = "cloudflare"
    AKAMAI = "akamai"
    PERIMETERX = "perimeterx"
    DATADOME = "datadome"
    IMPERVA = "imperva"
    CAPTCHA = "captcha"
    RATE_LIMITED = "rate_limited"
    FORBIDDEN = "forbidden"
    SOFT_BLOCK = "soft_block"
    UNKNOWN_BLOCK = "unknown_block"


@dataclass(frozen=True)
class ChallengeVerdict:
    challenge_type: ChallengeType
    evidence: str

    @property
    def blocked(self) -> bool:
        return self.challenge_type != ChallengeType.NONE


# Genuine challenge-page body text — only appears on an actual interstitial,
# never on a normal page merely served through/mentioning the vendor's CDN.
# This is the PRIMARY signal and is status-code-independent.
_VENDOR_BODY_SIGNATURES: list[tuple[ChallengeType, re.Pattern]] = [
    (ChallengeType.CLOUDFLARE, re.compile(
        r'checking your browser before accessing|just a moment\.\.\.|cf-browser-verification|'
        r'__cf_chl_rt_tk|enable javascript and cookies to continue|'
        r'attention required[\s\S]{0,300}cloudflare ray id', re.I)),
    (ChallengeType.AKAMAI, re.compile(r'access denied[\s\S]{0,200}reference #\d', re.I)),
    (ChallengeType.PERIMETERX, re.compile(r'press\s*&?\s*hold|px-captcha|/px/captcha', re.I)),
    (ChallengeType.DATADOME, re.compile(r'datadome[ -]?captcha|geo\.captcha-delivery\.com', re.I)),
    (ChallengeType.IMPERVA, re.compile(r'_incapsula_resource|incapsula incident id', re.I)),
]

# Header/cookie evidence that a vendor's *bot-management* product actively
# engaged — distinct from the vendor's CDN merely being in front of the site.
# Only trusted when paired with a suspicious status code (see below); on a 200
# with real content this is passthrough, not a block, and is not checked alone.
_VENDOR_HEADER_SIGNATURES: list[tuple[ChallengeType, re.Pattern]] = [
    (ChallengeType.CLOUDFLARE, re.compile(r'cf-ray|server:\s*cloudflare', re.I)),
    (ChallengeType.AKAMAI, re.compile(r'_abck=|ak_bmsc=', re.I)),
    (ChallengeType.PERIMETERX, re.compile(r'_px[0-9a-z]*=|x-px-', re.I)),
    (ChallengeType.DATADOME, re.compile(r'datadome=|x-datadome', re.I)),
    (ChallengeType.IMPERVA, re.compile(r'incap_ses_|visid_incap_|x-iinfo', re.I)),
]

_CHALLENGE_STATUS = {403, 503}

_CAPTCHA_RE = re.compile(r'recaptcha|hcaptcha|g-recaptcha|captcha-delivery|solve.{0,20}captcha', re.I)


def _headers_and_cookies_blob(headers: dict) -> str:
    return " ".join(f"{k}:{v}" for k, v in headers.items())


def classify(
    status: int,
    headers: dict,
    body: str,
    *,
    expected_min_bytes: int = 500,
    redirect_count: int = 0,
) -> ChallengeVerdict:
    """`expected_min_bytes` — a real listing/detail page is essentially never
    smaller than this; a 200 response far under it (justdial's 14-byte shell)
    is a block dressed up as success, not "the page is just short"."""
    hc_blob = _headers_and_cookies_blob(headers)
    body_head = body[:4000] if body else ""

    # Body evidence is trustworthy regardless of status — a real interstitial
    # says so in its own text.
    for challenge_type, body_re in _VENDOR_BODY_SIGNATURES:
        if body_re.search(body_head):
            return ChallengeVerdict(challenge_type, f"challenge_page_body:{challenge_type.value}")

    # Header/cookie evidence only counts alongside a status code that a normal
    # passthrough response would never carry — verified live: eleczo.com and
    # industrybuying.com both carry cf-ray on completely normal 200s.
    if status in _CHALLENGE_STATUS:
        for challenge_type, sig_re in _VENDOR_HEADER_SIGNATURES:
            if sig_re.search(hc_blob):
                return ChallengeVerdict(challenge_type, f"vendor_header+http_{status}:{challenge_type.value}")

    if _CAPTCHA_RE.search(body_head):
        return ChallengeVerdict(ChallengeType.CAPTCHA, "captcha_widget_detected")

    if redirect_count >= 4:
        return ChallengeVerdict(ChallengeType.UNKNOWN_BLOCK, f"redirect_loop:{redirect_count}")

    if status == 429:
        return ChallengeVerdict(ChallengeType.RATE_LIMITED, "http_429")
    if status == 403:
        return ChallengeVerdict(ChallengeType.FORBIDDEN, "http_403")
    if status == 202:
        # Verified live on smartshop.lk-ea.com: 202 on product pages is a
        # challenge/interstitial pattern, not a legitimate "accepted, processing"
        # response — no scraping target legitimately returns 202 for a GET.
        return ChallengeVerdict(ChallengeType.SOFT_BLOCK, "http_202")
    if status == 200 and len(body) < expected_min_bytes:
        # Verified live on justdial.com/Mumbai/Electricians: 200 status, 14-byte
        # empty <HTML></HTML> body — a block that never touches the status code.
        return ChallengeVerdict(ChallengeType.SOFT_BLOCK, f"suspiciously_small_200:{len(body)}b")

    return ChallengeVerdict(ChallengeType.NONE, "ok")
