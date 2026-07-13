"""HTTP-first extraction — mines JSON-LD, spec tables, price semantics, and
documents from raw HTML.

JSON-LD success never short-circuits extraction. It is one source among
several; every source is mined every time, exactly like the Playwright path
always did. BeautifulSoup is used for anything structural (tables, dl,
label/value pairs) — regex cannot parse nested/sibling HTML reliably and is
reserved here for text-pattern matching only (price/GST text, PDF keywords).
"""

import html as _html
import json
import re
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

_ADDTOCART_RE = re.compile(r'add[-_]?to[-_]?cart|addtocart|buy[-_]?now', re.I)
_PRICE_TEXT_RE = re.compile(r'[₹$€£]\s?[\d,]+(?:\.\d+)?')
_SOFT_404_RE = re.compile(
    r'nothing to see here|page not found|404 error|product (?:is )?(?:no longer|not) available|'
    r'we couldn.t find|this page (?:doesn.t|does not) exist',
    re.I,
)
# A real UI trigger for a specs section (heading/button/tab literally labelled
# "Specifications"), not the word appearing anywhere in unrelated body copy.
_SPEC_SECTION_MARKER_RE = re.compile(r'<(?:h[1-6]|button|a)[^>]*>[^<]{0,30}(?:specification|technical details)', re.I)
_LEGAL_JUNK_RE = re.compile(
    r'privacy|terms|disclosure|transparency act|cookie polic|accessibility|'
    r'refund polic|return polic|shipping polic',
    re.I,
)
_JUNK_LABEL_RE = re.compile(
    r'^(home|menu|search|cart|login|sign in|sign up|wishlist|compare|newsletter|'
    r'follow us|share|copyright|all rights reserved)$',
    re.I,
)

_PRODUCT_TYPES = {'Product', 'ProductGroup', 'IndividualProduct'}

# Named-field promotion — mirrors UniversalAgent's Playwright JS mapping so both
# extraction paths recognize the same spec keys the same way. Kept as data, not
# per-site branches, so this stays generic rather than Eleczo-specific.
_NAMED_FIELD_MAP: list[tuple[re.Pattern, str]] = [
    (re.compile(r'^brand$|brand name', re.I), 'brand'),
    # NOTE: "manufacturer details"/"manufacturer name" are deliberately NOT mapped
    # to `brand` here — verified live that they're often a full company+address
    # paragraph ("Schneider Electric India (P) Ltd. Notus IT Park, ..."), not a
    # clean brand string. _infer_brand() below extracts just the company name.
    (re.compile(r'model', re.I), 'model'),
    (re.compile(r'reference|part no|catalog no|cat\.? number', re.I), 'reference_no'),
    (re.compile(r'ampere|current rating', re.I), 'ampere_rating'),
    (re.compile(r'breaking capacity', re.I), 'breaking_capacity'),
    (re.compile(r'poles|pole', re.I), 'no_of_poles'),
    (re.compile(r'tripping|release|curve', re.I), 'tripping_type'),
    (re.compile(r'protection|^ip$', re.I), 'protection_type'),
    (re.compile(r'rated voltage|operating voltage|operational voltage', re.I), 'rated_voltage'),
]

# Generic cross-category vocabulary → `attributes{}` (not just electrical fields).
_GENERIC_ATTR_MAP: list[tuple[re.Pattern, str]] = [
    (re.compile(r'^voltage$|voltage rating', re.I), 'voltage'),
    (re.compile(r'wattage|^watt|power rating', re.I), 'wattage'),
    (re.compile(r'dimension|size \(l', re.I), 'dimensions'),
    (re.compile(r'^material$|material type', re.I), 'material'),
    (re.compile(r'^colou?r$', re.I), 'color'),
    (re.compile(r'^weight$|net weight', re.I), 'weight'),
    (re.compile(r'pressure rating|^pressure$', re.I), 'pressure'),
    (re.compile(r'^capacity$', re.I), 'capacity'),
    (re.compile(r'frequency', re.I), 'frequency'),
    (re.compile(r'^size$', re.I), 'size'),
    (re.compile(r'compatib', re.I), 'compatibility'),
    (re.compile(r'warranty', re.I), 'warranty'),
    (re.compile(r'country of origin', re.I), 'country_of_origin'),
    (re.compile(r'pack size|pack of', re.I), 'pack_size'),
    (re.compile(r'model number|model no', re.I), 'model_number'),
    (re.compile(r'technical standard|standard compliance', re.I), 'technical_standard'),
    (re.compile(r'certification|certificate', re.I), 'certification'),
]

_KNOWN_BRANDS = (
    'schneider electric', 'schneider', 'siemens', 'abb', 'havells', 'legrand',
    'lauritz knudsen', 'l&t', 'crompton', 'polycab', 'anchor', 'finolex',
)


def _clean(t) -> str | None:
    if not t:
        return None
    t = _html.unescape(re.sub(r'\s+', ' ', str(t)).strip())
    return t or None


def _og(soup: BeautifulSoup, prop: str) -> str | None:
    tag = soup.find('meta', attrs={'property': prop})
    return _clean(tag.get('content')) if tag else None


# ---------------------------------------------------------------------------
# JSON-LD
# ---------------------------------------------------------------------------

def _find_product_jsonld(soup: BeautifulSoup) -> dict | None:
    for script in soup.find_all('script', attrs={'type': 'application/ld+json'}):
        raw = script.string or script.get_text()
        if not raw:
            continue
        try:
            # Real JSON-LD is virtually always valid JSON as-is — try that first.
            data = json.loads(raw.strip())
        except Exception:
            try:
                # Fallback only: strip JS-style comments, but never "//" that's part
                # of a URL string (e.g. "@context": "https://schema.org/") — verified
                # live that a naive strip silently corrupts otherwise-valid JSON-LD.
                text = re.sub(r'(?<!:)//.*', '', raw)
                text = re.sub(r'/\*.*?\*/', '', text, flags=re.S)
                data = json.loads(text.strip())
            except Exception:
                continue

        candidates: list[dict] = []
        if isinstance(data, dict):
            if data.get('@type') in _PRODUCT_TYPES:
                candidates.append(data)
            elif isinstance(data.get('@graph'), list):
                candidates.extend(x for x in data['@graph'] if isinstance(x, dict) and x.get('@type') in _PRODUCT_TYPES)
        elif isinstance(data, list):
            candidates.extend(x for x in data if isinstance(x, dict) and x.get('@type') in _PRODUCT_TYPES)

        if candidates:
            return candidates[0]
    return None


# ---------------------------------------------------------------------------
# Specifications — tables, definition lists, label/value pairs
# ---------------------------------------------------------------------------

_DELIVERY_ESTIMATE_RE = re.compile(r'^\d+(?:\s?-\s?\d+)?\s*(?:day|days|hrs?|hours?)$', re.I)


def _is_junk_pair(key: str, value: str) -> bool:
    if not key or not value:
        return True
    if len(value) > 300:  # unrelated paragraph, not a spec value
        return True
    if _JUNK_LABEL_RE.match(key.strip()):
        return True
    if _LEGAL_JUNK_RE.search(key) or _LEGAL_JUNK_RE.search(value):
        return True
    if _DELIVERY_ESTIMATE_RE.match(value.strip()):
        # Generic shipping/delivery-estimate table (state/region -> "1-2 days"),
        # not a product spec — a common e-commerce pattern, not site-specific.
        return True
    return False


def _mine_spec_tables(soup: BeautifulSoup) -> dict[str, str]:
    specs: dict[str, str] = {}
    for table in soup.find_all('table'):
        for row in table.find_all('tr'):
            th = row.find(['th', 'td'], class_=re.compile(r'label', re.I)) or row.find('th')
            td = row.find('td', class_=re.compile(r'\bdata\b', re.I))
            if not td:
                cells = row.find_all(['th', 'td'])
                if len(cells) == 2 and th is None:
                    th, td = cells[0], cells[1]
            if th is None or td is None or th is td:
                continue
            key = _clean(th.get_text(' ', strip=True))
            value = _clean(td.get_text(' ', strip=True))
            if key and value and not _is_junk_pair(key, value):
                specs[key.lower()] = value
    return specs


def _mine_definition_lists(soup: BeautifulSoup) -> dict[str, str]:
    specs: dict[str, str] = {}
    for dl in soup.find_all('dl'):
        dts = dl.find_all('dt')
        dds = dl.find_all('dd')
        for dt, dd in zip(dts, dds):
            key = _clean(dt.get_text(' ', strip=True))
            value = _clean(dd.get_text(' ', strip=True))
            if key and value and not _is_junk_pair(key, value):
                specs[key.lower()] = value
    return specs


def _mine_label_value_pairs(soup: BeautifulSoup) -> dict[str, str]:
    """Adjacent-sibling `.label` / `.value` div pairs — a common non-table pattern."""
    specs: dict[str, str] = {}
    for label_el in soup.select('[class*="label" i]'):
        if label_el.name in ('th', 'dt'):
            continue  # already covered by table/dl mining
        value_el = label_el.find_next_sibling(class_=re.compile(r'value', re.I))
        if not value_el:
            continue
        key = _clean(label_el.get_text(' ', strip=True))
        value = _clean(value_el.get_text(' ', strip=True))
        if key and value and not _is_junk_pair(key, value):
            specs.setdefault(key.lower(), value)
    return specs


def _mine_accordion_and_tabs(soup: BeautifulSoup) -> dict[str, str]:
    """Accordion/tab panels sometimes hold key:value text (e.g. "Voltage: 220V")
    rather than a table — a lighter-weight, best-effort pass."""
    specs: dict[str, str] = {}
    panels = soup.select('[class*="accordion" i], [class*="collapse" i], [role="tabpanel"], [class*="tab-content" i]')
    for panel in panels:
        text = panel.get_text('\n', strip=True)
        for line in text.split('\n'):
            m = re.match(r'^([A-Za-z][A-Za-z0-9 ./&()-]{1,40}?)\s*[:\-]\s*(.{1,150})$', line.strip())
            if m:
                key, value = _clean(m.group(1)), _clean(m.group(2))
                if key and value and not _is_junk_pair(key, value):
                    specs.setdefault(key.lower(), value)
    return specs


def _promote_named_fields(specs: dict[str, str]) -> tuple[dict, dict]:
    """Split the raw specs dict into (named_fields, attributes) without losing
    anything — every key still ends up in the caller's `specifications` dump."""
    named: dict[str, str] = {}
    attributes: dict[str, str] = {}
    for key, value in specs.items():
        for pattern, field in _NAMED_FIELD_MAP:
            if pattern.search(key):
                named.setdefault(field, value)
                break
        for pattern, field in _GENERIC_ATTR_MAP:
            if pattern.search(key):
                attributes.setdefault(field, value)
                break
    return named, attributes


def _infer_brand(product_name: str | None, manufacturer_text: str | None) -> str | None:
    haystacks = [h.lower() for h in (manufacturer_text, product_name) if h]
    for brand in _KNOWN_BRANDS:
        for h in haystacks:
            if brand in h:
                return brand.title() if brand != 'l&t' else 'L&T'
    if manufacturer_text:
        # "Schneider Electric India (P) Ltd. Notus IT Park, ..." -> "Schneider Electric India"
        cut = re.split(r'\b(Ltd\.?|Pvt\.?|Private|Limited|Inc\.?|Corp\.?|\(P\))\b|\d', manufacturer_text)[0]
        cut = _clean(cut)
        if cut and 2 <= len(cut) <= 60:
            return cut
    return None


# ---------------------------------------------------------------------------
# Documents (PDFs/datasheets)
# ---------------------------------------------------------------------------

_DOC_HOSTING_PATH_RE = re.compile(r'/(pdf|download|datasheet|brochure|media/downloadable)/', re.I)
_DOC_FILE_EXT_RE = re.compile(r'\.(pdf|docx?|xlsx?)(\?|$)', re.I)


def _mine_documents(soup: BeautifulSoup, url: str) -> list[dict]:
    """Only trusts a link as a "document" when the URL itself is document-shaped
    (a real file extension, or a download/datasheet hosting path) — matching
    keywords against anchor TEXT alone is too easy to false-positive on, e.g. a
    "Manual Transfer Switches" *category* link contains the word "manual" but
    is an HTML page, not a document (verified live on Eleczo)."""
    documents = []
    seen = set()
    for a in soup.find_all('a', href=True):
        href = a['href']
        href_path = href.split('?')[0].lower()
        is_pdf = href_path.endswith('.pdf')
        is_doc_file = bool(_DOC_FILE_EXT_RE.search(href_path))
        is_doc_path = bool(_DOC_HOSTING_PATH_RE.search(href_path))
        if not (is_pdf or is_doc_file or is_doc_path):
            continue
        text = _clean(a.get_text(' ', strip=True)) or ''
        if _LEGAL_JUNK_RE.search(text) or _LEGAL_JUNK_RE.search(href):
            continue
        full = urljoin(url, href)
        if full in seen:
            continue
        seen.add(full)
        documents.append({'url': full, 'type': 'pdf' if is_pdf else 'document', 'label': text or None})
    return documents


# ---------------------------------------------------------------------------
# Images
# ---------------------------------------------------------------------------

def _mine_images(soup: BeautifulSoup, url: str, jsonld_images: list[str]) -> list[str]:
    images = list(jsonld_images)
    if not images:
        for img in soup.select('[class*="gallery" i] img, [class*="product-image" i] img'):
            src = img.get('data-src') or img.get('data-lazy-src') or img.get('src')
            if src:
                full = urljoin(url, src)
                if full not in images:
                    images.append(full)
    return images


# ---------------------------------------------------------------------------
# Price semantics — separate base vs tax-inclusive candidates, never assumed equal
# ---------------------------------------------------------------------------

def _num(text: str) -> float | None:
    m = re.search(r'[\d,]+(?:\.\d+)?', text or '')
    if not m:
        return None
    try:
        return float(m.group(0).replace(',', ''))
    except ValueError:
        return None


def _mine_price_semantics(soup: BeautifulSoup, jsonld_price: str | None, jsonld_currency: str | None) -> dict:
    """Returns {base_price, price_with_tax, gst, currency} — never mirrors one
    source into both fields without page evidence they're the same number."""
    result = {'base_price': None, 'price_with_tax': None, 'gst': None, 'currency': jsonld_currency}

    # Magento-standard pattern, verified live on Eleczo: data-price-type tells us
    # unambiguously which number is which — this is the highest-confidence source.
    tax_incl_el = soup.select_one('[data-price-type="finalPrice"], .price-including-tax[data-price-type]')
    tax_excl_el = soup.select_one('[data-price-type="basePrice"], .price-excluding-tax[data-price-type]')

    incl_val = _num(tax_incl_el.get_text(' ', strip=True)) if tax_incl_el else None
    excl_val = _num(tax_excl_el.get_text(' ', strip=True)) if tax_excl_el else None

    currency_symbol = None
    for el in (tax_incl_el, tax_excl_el):
        if el:
            m = re.search(r'[₹$€£]', el.get_text())
            if m:
                currency_symbol = m.group(0)
                break

    if incl_val is not None:
        result['price_with_tax'] = f"{currency_symbol or ''}{incl_val:,.2f}".strip()
    if excl_val is not None:
        result['base_price'] = f"{currency_symbol or ''}{excl_val:,.2f}".strip()

    if incl_val is not None and excl_val is not None and excl_val > 0:
        pct = round((incl_val - excl_val) / excl_val * 100)
        if 0 < pct <= 40:  # sane GST/VAT range — reject noise from unrelated numbers
            result['gst'] = f"{pct}%"

    # Explicit "18% GST" / "GST 18%" text as a secondary source when the price pair
    # above didn't yield one.
    if not result['gst']:
        m = re.search(r'(\d{1,2})\s?%\s*GST|GST\s*[@:]?\s*(\d{1,2})\s?%', soup.get_text(' ', strip=True), re.I)
        if m:
            result['gst'] = f"{m.group(1) or m.group(2)}%"

    # Fall back to the single JSON-LD price only if the page gave us nothing more
    # specific — and only into ONE field (price_with_tax, per schema.org convention
    # that a bare offer price is what the customer pays), never mirrored into both.
    if result['price_with_tax'] is None and result['base_price'] is None and jsonld_price:
        result['price_with_tax'] = f"{(jsonld_currency or '').strip()} {jsonld_price}".strip()

    if not result['currency'] and result['price_with_tax']:
        text = result['price_with_tax']
        if '₹' in text or re.search(r'\bRs\.?\b', text):
            result['currency'] = 'INR'
        elif '$' in text:
            result['currency'] = 'USD'
        elif '€' in text:
            result['currency'] = 'EUR'
        elif '£' in text:
            result['currency'] = 'GBP'

    return result


# ---------------------------------------------------------------------------
# Main extraction
# ---------------------------------------------------------------------------

def extract(html: str, url: str) -> dict:
    soup = BeautifulSoup(html, 'lxml')

    result = {
        'url': url, 'product_name': None, 'sku': None, 'price_with_tax': None,
        'base_price': None, 'gst': None, 'currency': None, 'category': None,
        'image': None, 'images': [], 'pdf_url': None, 'documents': [],
        'specifications': {}, 'attributes': {}, 'brand': None, 'model': None,
        'reference_no': None,
    }
    # Internal-only, stripped before this dict ever reaches a public response —
    # see UniversalAgent.accept() and api/routers/scrape.py normalize_item().
    meta = {'has_product_jsonld': False}

    jsonld_price = None
    jsonld_currency = None
    jsonld_images: list[str] = []

    prod = _find_product_jsonld(soup)
    if prod:
        meta['has_product_jsonld'] = True
        result['product_name'] = _clean(prod.get('name'))
        if prod.get('sku'):
            result['sku'] = _clean(prod['sku'])
        brand = prod.get('brand')
        if isinstance(brand, str):
            result['brand'] = _clean(brand)
        elif isinstance(brand, dict):
            result['brand'] = _clean(brand.get('name'))

        images = prod.get('image')
        if isinstance(images, str):
            images = [images]
        if isinstance(images, list):
            jsonld_images = [urljoin(url, i if isinstance(i, str) else (i or {}).get('url', '')) for i in images if i]
            jsonld_images = [i for i in jsonld_images if i]

        offers = prod.get('offers')
        if offers:
            offer = offers[0] if isinstance(offers, list) else offers
            if isinstance(offer, dict) and offer.get('price'):
                jsonld_price = offer['price']
                jsonld_currency = offer.get('priceCurrency') or None

        for prop in (prod.get('additionalProperty') or []):
            if isinstance(prop, dict) and prop.get('name') and prop.get('value'):
                result['specifications'][str(prop['name']).strip().lower()] = _clean(prop['value'])

    # --- Everything below runs regardless of JSON-LD success — mining, not a
    # --- fallback chain. This is the fix for the JSON-LD short-circuit bug.
    for miner in (_mine_spec_tables, _mine_definition_lists, _mine_label_value_pairs, _mine_accordion_and_tabs):
        for key, value in miner(soup).items():
            result['specifications'].setdefault(key, value)

    named, attributes = _promote_named_fields(result['specifications'])
    for field, value in named.items():
        if not result.get(field):
            result[field] = value
    result['attributes'] = attributes

    if not result['product_name']:
        result['product_name'] = _og(soup, 'og:title')

    if not result['brand']:
        result['brand'] = _infer_brand(result['product_name'], result['specifications'].get('manufacturer details'))

    result['documents'] = _mine_documents(soup, url)
    pdf_docs = [d for d in result['documents'] if d['type'] == 'pdf']
    if pdf_docs:
        result['pdf_url'] = pdf_docs[0]['url']

    result['images'] = _mine_images(soup, url, jsonld_images)
    if not result['images']:
        og_image = _og(soup, 'og:image')
        if og_image:
            result['images'] = [urljoin(url, og_image)]
    if result['images']:
        result['image'] = result['images'][0]

    price = _mine_price_semantics(soup, jsonld_price, jsonld_currency)
    result.update(price)

    result['_meta'] = meta
    return result


def strip_internal(data: dict) -> dict:
    """Remove every internal-only key before a result crosses into public output."""
    return {k: v for k, v in data.items() if not k.startswith('_')}


# ---------------------------------------------------------------------------
# Completeness — two tiers, plus evidence-based fallback reasoning
# ---------------------------------------------------------------------------

def core_completeness(data: dict) -> bool:
    has_title = bool(data.get('product_name'))
    has_price = bool(data.get('price_with_tax') or data.get('base_price'))
    has_image = bool(data.get('images'))
    has_id = bool(data.get('sku') or data.get('model') or data.get('reference_no'))
    return has_title and has_image and (has_price or has_id)


def rich_completeness(data: dict) -> dict:
    """Per-category flags, not a single score — a site can genuinely lack a
    PDF and that's not "incomplete", it's just that field being unavailable."""
    return {
        'missing_specs': not bool(data.get('specifications')),
        'missing_documents': not bool(data.get('documents')),
        'missing_brand_model': not (data.get('brand') and data.get('model')),
        'missing_price_semantics': not bool(data.get('gst')),
    }


def needs_fallback(data: dict, soup_or_html) -> tuple[bool, str | None]:
    """Evidence-based: only fall back to Playwright when there's a concrete
    reason to believe the missing data is dynamically rendered, not just
    genuinely absent from this product."""
    if not core_completeness(data):
        return True, 'insufficient_core_fields'

    html_text = soup_or_html if isinstance(soup_or_html, str) else str(soup_or_html)
    rich = rich_completeness(data)

    # Only treat missing specs as "dynamic" if the page has an actual UI trigger
    # for one (a heading/button/tab literally labelled "Specifications") that our
    # mining came up empty on — not just the word appearing anywhere in body copy.
    # Verified live: a bare full-text search false-triggers on sites (e.g. a shoe
    # store) that mention "specification" in unrelated marketing text but have no
    # real spec section at all, forcing a wasted Playwright fallback every time.
    if rich['missing_specs'] and _SPEC_SECTION_MARKER_RE.search(html_text):
        return True, 'dynamic_specs_required'

    # Same idea for a datasheet/download control whose target isn't a plain href.
    if rich['missing_documents'] and re.search(r'datasheet|download.{0,20}pdf', html_text, re.I):
        return True, 'dynamic_documents_required'

    return False, None


def completeness_score(data: dict) -> int:
    """Kept for backward-compat callers; prefer core_completeness/rich_completeness."""
    score = 3 if data.get('_meta', {}).get('has_product_jsonld') else 0
    score += 1 if data.get('product_name') else 0
    score += 2 if (data.get('price_with_tax') or data.get('base_price')) else 0
    score += 2 if (data.get('sku') or data.get('model')) else 0
    score += 1 if data.get('images') else 0
    score += 2 if data.get('specifications') else 0
    return score


def is_sufficient(data: dict) -> bool:
    """Retained name for the call site in UniversalAgent, now backed by the
    core/rich split — core must be solid; rich gaps only force a fallback when
    `needs_fallback` finds concrete evidence they're dynamically rendered."""
    return core_completeness(data)


def validity_score(data: dict, html: str, url: str) -> tuple[int, dict]:
    """Same class-name-independent signals as UniversalAgent's DOM-based
    checker (URL shape, distinct-price count, JSON-LD, add-to-cart keyword),
    computed from raw HTML instead of a live DOM. Rejects category/hub pages
    fetched via HTTP before they'd otherwise pass through as fake products.
    """
    score = 0
    pos: list[str] = []
    neg: list[str] = []

    if data.get('_meta', {}).get('has_product_jsonld'):
        score += 3
        pos.append('product_jsonld')
    if data.get('sku') or data.get('reference_no'):
        score += 2
        pos.append('sku_or_reference')
    price_text = data.get('price_with_tax') or data.get('base_price') or ''
    if price_text and re.search(r'\d', price_text):
        score += 2
        pos.append('valid_price')
    if _ADDTOCART_RE.search(html):
        score += 2
        pos.append('add_to_cart')
    if data.get('specifications'):
        score += 2
        pos.append('spec_table')
    if data.get('images'):
        score += 1
        pos.append('gallery')
    if _SOFT_404_RE.search(data.get('product_name') or '') or _SOFT_404_RE.search(html[:5000]):
        # Verified live: a soft-404 ("Nothing To See Here") page can still carry a
        # generic og:image and a stray price from a "you might like" widget, which
        # would otherwise clear core_completeness and get returned as a fake product.
        score -= 6
        neg.append('soft_404_page')

    last_segment = [p for p in urlparse(url).path.split('/') if p][-1:] or ['']
    last_token = last_segment[0].split('-')[-1] if last_segment[0] else ''
    if re.search(r'[a-zA-Z]', last_token) and re.search(r'\d', last_token) and len(last_token) >= 6:
        score += 1
        pos.append('sku_shaped_url')
    elif last_token.isdigit() and 0 < len(last_token) <= 6:
        score -= 1
        neg.append('numeric_id_url')

    unique_prices = set(_PRICE_TEXT_RE.findall(html))
    if len(unique_prices) >= 6:
        score -= 2
        neg.append(f'many_distinct_prices:{len(unique_prices)}')

    return score, {'positive': pos, 'negative': neg}
