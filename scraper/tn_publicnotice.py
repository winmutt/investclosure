"""TN Public Notice foreclosure scraper — tnpublicnotice.com via Camoufox.

Turnstile challenges are solved in-browser by the camoufox page itself
(no third-party solving service).


tnpublicnotice.com is the "Public Notice" ASP.NET WebForms platform (shared
base in :mod:`scraper.publicnotice_base`). Scrapes foreclosure public notices
for TN mountain counties, keeps only county-trustee *tax* sales, and enriches
acreage/address from TNMap via the street address.
"""
from __future__ import annotations
import datetime
import logging
import re
import sys
from typing import List, Optional

from .base import PropertyData
from .config import (
    config,
    TNFORECLOSURES_BASE_URL,
    TNFORECLOSURES_TURNSTILE_SITE_KEY,
    TNFORECLOSURES_POPULAR_SEARCH_VALUE,
    TN_FORECLOSURE_COUNTIES,
)
from .publicnotice_base import (
    PublicNoticeScraper,
    dedup_by_content,
    extract_street_address,
    PER_PAGE_SELECT,
    normalize_notice_text,
)
from .rawlog import log_raw
from .courthouses import is_courthouse_address

logger = logging.getLogger(__name__)

COUNTY_SET = set(TN_FORECLOSURE_COUNTIES)

# Only process notices published within this many days (the grid is sorted by
# publication date, newest first, so we paginate until we pass the cutoff).
LOOKBACK_DAYS = 7

_MONTHS = {m: i for i, m in enumerate(
    ["January", "February", "March", "April", "May", "June", "July",
     "August", "September", "October", "November", "December"], 1)}

_DATE_RE = re.compile(
    r"(?:(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday),\s*)?"
    r"([A-Z][a-z]+)\s+(\d{1,2}),\s+(\d{4})"
)


def _row_mentions_county(text: str, county: str) -> bool:
    """True when *text* names ``county`` as a "<Name> County" mention.

    Used to tell legitimate cross-county rows (Knox-published notice for
    a Sevier County Courthouse sale) from true filter leaks: the former
    mention the searched county as a property/venue county.
    """
    if not text or not county:
        return False
    name = county.replace("_", " ").strip()
    if not name:
        return False
    return re.search(r"\b%s\s+County\b" % re.escape(name),
                     text, re.IGNORECASE) is not None


def _parse_notice_date(text: str):
    """Extract the leading publication date (e.g. 'Tuesday, August 25, 2026')."""
    if not text:
        return None
    m = _DATE_RE.search(text)
    if not m:
        return None
    mon = _MONTHS.get(m.group(1).title())
    if not mon:
        return None
    try:
        return datetime.date(int(m.group(3)), mon, int(m.group(2)))
    except Exception:
        return None


# TN county-trustee tax-sale notices are published as a single notice containing
# a *table* of delinquent parcels. Each parcel row ends with a "Total:$<amount>"
# marker; we split the notice into one listing per parcel (mirroring
# ga_publicnotice's bundled-notice handling).
_TN_TOTAL_RE = re.compile(r"Total:\s*\$[\d,]+\.\d{2}")
_TN_PARCEL_ID_RE = re.compile(r"(\d{2,3}-[A-Za-z]/[A-Za-z\d]+/\d+\.\d{2})")
# Labeled space/dash-separated assessor IDs used by mortgage-trustee notices:
# "Parcel Number: 068B A 025.00 000", "Tax ID: 085M A 030.00 000",
# "Tax Id Number(s): 025 027.00 000", "Tax Map Identification No.: 082NK024".
# (Slash-format above covers tax-list tables.) The capture must start with a
# digit: bare "tax identification number" prose (no Map/No. label) must NOT
# match, otherwise the capture becomes the garbage "entification number".
_TN_LABELED_PARCEL_RE = re.compile(
    r"(?:parcel\s+number|tax\s+ids?\b|tax\s+parcel\s+id"
    r"|tax\s+map\s+(?:identification\s+)?no\.?)"
    r"(?:\s+number\(s\))?"
    r"\s*:?\s*([0-9][0-9A-Z \-.]{3,29})",
    re.IGNORECASE)
# Bare assessor map IDs ("Parcel ID: 049DE010") — no separators at all.
_TN_BARE_PARCEL_RE = re.compile(
    r"parcel\s+ids?\b\s*:?\s*([0-9][0-9A-Z]{5,11})\b",
    re.IGNORECASE)
# Trailing prose glommed onto a labeled capture ("040M-D-02602-000 Property
# Address: ...") — never part of an assessor ID.
_TN_PARCEL_TRAIL_RE = re.compile(
    r"\s+(Property|Street|Current|Owner|Land|Situated|Being|Map)\b.*$",
    re.IGNORECASE)


def _tn_extract_parcel(text: str) -> Optional[str]:
    """Return the assessor parcel/Tax ID from notice *text*, or None.

    Tries the slash-format tax-table ID first, then labeled space/dash
    formats ("Parcel Number:", "Tax ID:", "Tax Id Number(s):").
    """
    if not text:
        return None
    m = _TN_PARCEL_ID_RE.search(text)
    if m:
        return m.group(1).strip()
    m = _TN_BARE_PARCEL_RE.search(text)
    if m:
        return m.group(1).strip()[:40]
    # Notices hard-wrap the ID across lines ("136N-B-\n016.00") — flatten
    # whitespace before the labeled search so wrapped IDs still match.
    flat = re.sub(r"\s+", " ", text)
    m = _TN_LABELED_PARCEL_RE.search(flat)
    if m:
        # A wrapped line break flattens to a space ("136N-B- 016.00") —
        # rejoin around hyphens; inter-block spaces are significant.
        pin = re.sub(r"\s*-\s*", "-", m.group(1))
        pin = _TN_PARCEL_TRAIL_RE.sub("", pin).strip(" .,;")
        return pin[:40] if len(pin) >= 5 else None
    return None
_TN_LIST_HEADER_RE = re.compile(
    r"Owner\s+Property\s*Address\s+Parcel\s*Numbers?|Parcel\s*Numbers",
    re.IGNORECASE)
_TN_ADDR_RE = re.compile(
    r"(\d{1,5}\s+[A-Za-z0-9.]+(?:\s+[A-Za-z0-9.]+){0,4}\s+(?:STREET|ST|AVENUE|"
    r"AVE|BOULEVARD|BLVD|DRIVE|DR|ROAD|RD|LANE|LN|HIGHWAY|HWY|COURT|CT|CIRCLE|"
    r"CIR|PARKWAY|PKWY|PIKE|WAY|TRAIL)\.?(?:\s+\d{1,5}(?![-/0-9]))?)",
    re.IGNORECASE,
)
_TN_ADDR_NO_NUM_RE = re.compile(
    r"([A-Za-z0-9.]+(?:\s+[A-Za-z0-9.]+){0,3}\s+(?:STREET|ST|AVENUE|AVE|"
    r"BOULEVARD|BLVD|DRIVE|DR|ROAD|RD|LANE|LN|HIGHWAY|HWY|COURT|CT|CIRCLE|CIR|"
    r"PARKWAY|PKWY|PIKE|WAY|TRAIL)\.?(?:\s+\d{1,5}(?![-/0-9]))?)",
    re.IGNORECASE,
)
_TN_SALE_DATE_RE = re.compile(
    r"(January|February|March|April|May|June|July|August|September|October|"
    r"November|December)\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})",
    re.IGNORECASE,
)
# Day-first variant: "on the 7th day of October, 2026". The ordinal may
# be split ("7 th") after space normalization, so allow the gap.
_TN_SALE_DATE_RE2 = re.compile(
    r"(?:on\s+the\s+)?(\d{1,2})\s*(?:st|nd|rd|th)?\s+day\s+of\s+"
    r"(January|February|March|April|May|June|July|August|September|October|"
    r"November|December),?\s+(\d{4})",
    re.IGNORECASE,
)
# Numeric sale dates ("auction will be on 11/10/2026") — only accepted
# immediately after a sale anchor, since recording dates use the same
# format ("recorded on 12/11/2006").
_TN_SALE_DATE_NUMERIC_RE = re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b")
_TN_ACRES_RE = re.compile(r"(\d[\d,]*\.?\d*|\.\d+)\s*(?:acres?|acs?|AC)\b",
                             re.IGNORECASE)
# Acreage stated for the granted tract ("containing…", "having an area of…").
_GRANT_ACRES_RE = re.compile(
    r"containing|having an area of|with an area of|comprising|"
    r"consisting of|embracing", re.IGNORECASE)
# Acreage carved back out (exceptions, reservations, non-encumbered slivers).
_EXCEPT_ACRES_RE = re.compile(
    r"except|exclud|does not encumber|reserving|reservation|subject to",
    re.IGNORECASE)
# Sale-venue language — an address here is where the auction happens
# (often the courthouse), NOT the property being sold. "Suite" marks
# office addresses (attorney/trustee offices), never land parcels.
_VENUE_RES = ("courthouse", "court house", "county court", "front door",
              "main door", "court door", "in front of")
# Attorney/trustee footer blocks (debt-collector mini-miranda, firm contact
# info, publication details) — addresses here are law offices, not property.
_FOOTER_RES = ("attempt to collect a debt", "fx:", "fax:", "publication",
               "for more information", "contact us")
# Header attorney blocks (trustee identification before the legal
# description) — same problem, narrower window (these phrases sit directly
# adjacent to firm addresses).
_HEADER_ATTY_RES = ("substitute trustee", "co-substitute", "registered agent")
# County-facility fragments are never private property addresses.
_COURT_FRAG_RE = re.compile(
    r"county\s+(court|courthouse|office|building|government)"
    r"|(?:in\s+the\s+)?(?:chancery|circuit|criminal|juvenile|general\s+"
    r"sessions|probate|bankruptcy|superior|district)\s+court\b",
    re.IGNORECASE)
# Zip carry-over: consolidated taxpayer lists print defendant mailing
# addresses that end with a state zip ("Clermont, FL 34711"); the next
# caption text glued after it ("34711 IN THE CHANCERY COURT") starts with
# that zip as if it were a house number. House numbers are <=4 digits, so
# any candidate whose leading token is 5 digits straight after a two-letter
# state code is the previous line's postal zip, not an address.
_STATE_ZIP_LEAD_RE = re.compile(r"\b[A-Z]{2}\s*\d{5}$")
# Verbs anchoring the actual auction date (vs deed/loan/modification dates).
_SALE_VERBS = ("offer for sale", "offered for sale", "will sell",
               "sell at public", "sale date", "date of sale", "auction",
               "trustee's sale", "substitute trustee", "sale")

# Anchors that positively identify the AUCTION date: sale-intent phrases
# immediately before the date ("will be on 11/10/2026", "will be held",
# "at 10:00 a.m. on October 23, 2026", weekday before the date).
_STRONG_SALE_ANCHORS = (
    "will be on", "will be held", "will sell", "will sell on", "will, on",
    "will offer", "offer for sale", "offered for sale", "sale will",
    "auction will", "continued to", "resold", "re-sold",
    "now be held", "re sale", "resale", "sale date", "sale will be",
    "proceed to sell", "sell the below", "sell the below-mentioned",
    "will proceed",
)
_TIME_BEFORE_RE = re.compile(r"at\s+\d{1,2}:\d{2}\s*(?:a\.?m\.?|p\.?m\.?)?",
                            re.IGNORECASE)
_WEEKDAY_RE = re.compile(r"(mon|tues|thurs|wednes|fri|satur|sun)day[ ,]",
                         re.IGNORECASE)
# Anchors that mark a NON-sale date: deed/loan recitals ("Deed of Trust
# dated March 30, 2023", "recorded on 12/11/2006"), publication stamps,
# and the CFPB anti-loan-stealing boilerplate ("on or after March 1, 2026")
# that many TN trustee notices print verbatim.
_DEED_ANCHORS = (
    "dated", "record", "book", "page", "roll", "image", "instrument",
    "executed", "warrant", "amend", "modified", "assignment", "effective",
    "on or after", "publish", "of record", "birth",
)
# Strong anchors may sit a little farther back than the deed anchors.
_STRONG_WINDOW = 60
_DEED_WINDOW = 45
# Month-name dates without a sale anchor are only trusted inside this
# window around today (sale notices advertise sales a few days-ahead to
# ~2 years out; a 1997 date in a 2026 notice is a deed).
_SALE_PLAUSIBLE_MIN_DAYS = 180   # days before today
_SALE_FUTURE_MAX_YEARS = 2


# Phrases that open the legal description — an address after one of these
# is the property even when sale-venue language appears nearby (the sale
# terms flow straight into "...the following described tract: ... known
# as Warren Lane").
_DESCRIPTION_BOUNDARY_RE = re.compile(
    r"following described|described as|to-wit|situate|lying and being|"
    r"more particularly|known and designated as|designated as|tract no\.?",
    re.IGNORECASE)
# Contact markers after a candidate mean it's the trustee/attorney's
# office ("FARINASH & STOFAN\n7047 Lee Highway...\njdf@..."), never the
# property being sold.
_CONTACT_AFTER_RE = re.compile(
    r"@|\bBPR\b|\bEsq\.?|\b\(\d{3}\)\s*\d{3}[-.]\d{4}"
    r"|\b\d{3}[-.]\d{3}[-.]\d{4}\b",
    re.IGNORECASE)


def _in_venue_context(text: str, pos: int, window: int = 150) -> bool:
    before = text[max(0, pos - window):pos]
    if not any(k in before.lower() for k in _VENUE_RES):
        return False
    # A legal-description boundary between the venue language and the
    # address means we've moved on to the property itself.
    return _DESCRIPTION_BOUNDARY_RE.search(before) is None


def _reject_match(text: str, pos: int, match_text: str) -> bool:
    """True when an address candidate is venue/attorney/junk text."""
    if _JUNK_ADDR_RE.search(match_text):
        return True
    if re.match(r"(19|20|21)\d\d\b", match_text.strip()):
        # Leading 4-digit year glued on ("October 8, 2026 at 200 East ...").
        return True
    if _COURT_FRAG_RE.search(match_text):
        return True
    if _in_venue_context(text, pos):
        return True
    back200 = text[max(0, pos - 200):pos].lower()
    if any(k in back200 for k in _FOOTER_RES):
        return True
    back100 = text[max(0, pos - 100):pos].lower()
    if any(k in back100 for k in _HEADER_ATTY_RES):
        return True
    leading = re.match(r"\d+", match_text or "")
    if leading and len(leading.group(0)) >= 5:
        # 5-digit "house number" straight after a two-letter state code
        # ("Clermont, FL |34711 IN THE ...") is the previous line's zip.
        before = (text[max(0, pos - 8):pos] or "").rstrip()
        if re.search(r"\b[A-Z]{2}$", before):
            return True
    return False


def _tn_extract_sale_date(text: str):
    """Auction date: prefer dates anchored by sale intent, reject deed dates.

    Deed-of-trust recitals lead with old dates ("Deed of Trust dated June
    7, 2008") and the federal anti-evisitation boilerplate prints a fixed
    "March 1, 2026"; the real auction date sits next to sale intent
    ("Sale at public auction will be on 11/10/2026", "at 10:00 a.m. on
    October 23, 2026", "on the 7th day of October, 2026"). A candidate is
    rejected when a deed/publication anchor precedes it ("dated",
    "recorded", "Publish:", "on or after"), and unanchored month-name
    dates outside a plausible sale window are dropped. Ties go to the
    later date (continuances read later).
    """
    if not text:
        return None
    text = normalize_notice_text(text)
    today = datetime.date.today()
    min_iso = (today - datetime.timedelta(days=_SALE_PLAUSIBLE_MIN_DAYS)).isoformat()
    max_iso = today.replace(year=today.year + _SALE_FUTURE_MAX_YEARS).isoformat()

    cands = []
    for m in _TN_SALE_DATE_RE.finditer(text):
        cands.append((m, m.group(1), m.group(2), m.group(3), False, False))
    for m in _TN_SALE_DATE_RE2.finditer(text):
        # "on the 7th day of October, 2026" — day-first phrasing is itself
        # a sale-date convention in these notices.
        cands.append((m, m.group(2), m.group(1), m.group(3), True, False))
    for m in _TN_SALE_DATE_NUMERIC_RE.finditer(text):
        cands.append((m, None, m.group(2), m.group(3), False, True))

    scored = []
    for m, mon_name, day, year, day_first, numeric in cands:
        mon = int(m.group(1)) if numeric else _MONTHS.get(
            str(mon_name).title())
        if not mon:
            continue
        try:
            iso = datetime.date(int(year), mon, int(day)).isoformat()
        except (TypeError, ValueError):
            continue
        if not (min_iso <= iso <= max_iso):
            # Notices publish sales a few days-ahead to ~2 years out;
            # anything else is a deed (1997) or a quoted prior sale (2021).
            continue
        before = text[max(0, m.start() - _STRONG_WINDOW):m.start()].lower()
        strong = (any(a in before for a in _STRONG_SALE_ANCHORS)
                  or _WEEKDAY_RE.search(before[-25:]) is not None
                  or _TIME_BEFORE_RE.search(before) is not None
                  or day_first)
        # Deed/publication anchors only reject UNanchored candidates; a
        # date right after "will be on" is the sale even if the sentence
        # also cites a book/page.
        if not strong and any(a in before[-_DEED_WINDOW:]
                              for a in _DEED_ANCHORS):
            continue
        if numeric and not strong:
            # numeric dates (recording/instrument numbers) only count
            # right after a sale anchor
            continue
        # Sale-intent anchored dates beat unanchored ones outright; among
        # equally-anchored dates the later one wins (continuances read
        # later). Weak verb counts are NOT summed into the key — an
        # unanchored boilerplate date sitting amid sale vocabulary must
        # never outvote an anchored one.
        scored.append((bool(strong), iso))
    if not scored:
        return None
    scored.sort(key=lambda t: (t[0], t[1]))
    return scored[-1][1]


# Measurement words mark metes-and-bounds course fragments ("250 feet of
# Warren Lane", "95.89 feet"), never street addresses. Legal-role words
# ("Owner", "Parcel Numbers", "Plaintiff") mark table headers/captions.
# ("Estate" alone is NOT junk — "Glenview Estate Road" is a real street;
# only "estate is/of" deed fragments qualify, handled by known-as order.)
# "of record" marks deed-registry prose ("2023 and of record in Book..."),
# never a street address.
_JUNK_ADDR_RE = re.compile(
    r"\b(feet|foot|miles?|chains?|poles?|rods?|perches?|acres?|owner|"
    r"parcel|plaintiff|defendant|deceased|docket|estate\s+(is|of)|"
    r"discrepancy|inconsisten|of\s+record)\b",
    re.IGNORECASE)


_LEAD_CONNECTORS_RE = re.compile(
    r"^(?:at|of|on|in|near|by|from)\s+", re.IGNORECASE)


def _clean_candidate(text: str) -> str:
    """Strip prepositions glommed onto a match ("at 200 East Race Street")."""
    prev = None
    text = re.sub(r"\s+", " ", (text or "").strip())
    while prev != text:
        prev = text
        text = _LEAD_CONNECTORS_RE.sub("", text).strip()
    return re.sub(r"\s+", " ", text)[:120]


def _tn_extract_address(block: str, county: str = ""):
    if not block:
        return None
    block = normalize_notice_text(block)

    # Consolidated delinquent-taxpayer lists (county chancery Exhibit "A",
    # printed monthly by counties like Grainger: "1. Adams, Paul N. 156
    # Shadow Lane ..." ×76) have no single subject property — every street
    # match belongs to a *different* defendant. Starting at the generic
    # scans below we don't fabricate an address; the row stays parcel-backed
    # (or parcel-less) instead of pointing Google Maps at defendant #40's
    # mailing address. The labeled/known-as checks above still win because
    # they name THE subject property outright.
    _defendant_list = len(
        re.findall(r"\b\d{1,3}\.\s+[A-Z][a-z]+[a-z.]*,", block)) >= 5

    def _usable(m):
        text = _clean_candidate(m.group(1))
        if not text:
            return False
        if _CONTACT_AFTER_RE.search(block[m.end():m.end() + 150]):
            return False
        return text and (not _reject_match(block, m.start(), text)
                         and not is_courthouse_address(text, county, "TN"))

    # Explicitly labeled property address wins outright ("PROPERTY
    # ADDRESS: ... believed to be 5224 HORSESTALL DRIVE, KNOXVILLE, TN
    # 37918") — it outranks grantor-name fragments ("MICHAEL ANTHONY ST")
    # the suffix patterns can surface.
    lab = re.search(
        r"(?:property\s+address|address\s+of\s+(?:the\s+)?property)\s*:?\s*"
        r"[^\n\d]*?(\d[^\n]{4,100}?(?:TN|Tennessee)\.?(?:,?\s*\d{5})?)",
        block, re.IGNORECASE)
    if lab:
        addr = _clean_candidate(lab.group(1).rstrip(",. "))
        if addr and not _reject_match(block, lab.start(1), addr) \
                and not is_courthouse_address(addr, county, "TN"):
            return addr

    # The subject property's own name first ("tract ... known as Warren
    # Lane") — deed fragments elsewhere in the notice ("estate is 200
    # Warren Lane", metes courses) must not outrank it.
    known = re.search(r"known as\s+(" + _TN_ADDR_NO_NUM_RE.pattern + r")",
                      block, re.IGNORECASE)
    if known:
        addr = _clean_candidate(known.group(1).rstrip(",. "))
        if addr and not _reject_match(block, known.start(1), addr) \
                and not is_courthouse_address(addr, county, "TN"):
            return addr
    # Then the *last* surviving numbered address: each parcel row ends with
    # a "Total:$" marker, so the parcel's own street address sits near the
    # end of its block (the leading preamble, e.g. "2026 IN THE CHANCERY
    # COURT", would otherwise be matched first). Venue matches ("in front
    # of the ... Courthouse, 8095 Rutledge Pike") name the auction site.
    if _defendant_list:
        return None
    for m in reversed(list(_TN_ADDR_RE.finditer(block))):
        if _usable(m):
            return _clean_candidate(m.group(1))
    for m in reversed(list(_TN_ADDR_NO_NUM_RE.finditer(block))):
        if _usable(m):
            return _clean_candidate(m.group(1))
    return None


def _tn_parse_acres(block: str):
    """Granted-tract acreage; skips exception-clause slivers.

    Legal descriptions often state the sold area ("having an area of 0.74
    acres") AND carve-outs ("does not encumber the premises (.95 acres)").
    Prefer grant-context mentions; leading-decimal values (".95" -> 0.95)
    parse correctly;     exception-only text yields None.
    """
    if not block:
        return None
    block = normalize_notice_text(block)
    cands = []
    for m in _TN_ACRES_RE.finditer(block):
        try:
            v = float(m.group(1).replace(",", ""))
        except Exception:
            continue
        if not (0.1 < v < 10000):
            continue
        ctx = block[max(0, m.start() - 80):m.start()]
        if _EXCEPT_ACRES_RE.search(ctx):
            rank = 2
        elif _GRANT_ACRES_RE.search(ctx):
            rank = 0
        else:
            rank = 1
        cands.append((rank, m.start(), v))
    if not cands:
        return None
    cands.sort(key=lambda t: (t[0], t[1]))
    if cands[0][0] == 2:
        return None
    return cands[0][2]


def _tn_parse_parcels(text: str, county: str, auction_date: str, detail_url: str,
                      kind: str = "tax_foreclosure"):
    """Split a consolidated TN tax-sale notice into per-parcel listings.

    Each parcel row in the delinquent-tax table terminates with a
    ``Total:$<amount>`` marker; we slice the notice into one block per parcel
    and extract address / parcel number / acres from each block. Returns an
    empty list when the notice has no parcel table (caller falls back to a
    single consolidated record). ``kind`` tags the parcel rows
    (``tax_foreclosure`` or ``mortgage_foreclosure``).
    """
    if not text:
        return []
    # The PDF text is frequently delivered space-stripped (e.g.
    # "NOTICEOFSULLIVANCOUNTY..."), which breaks the whitespace-dependent
    # address regexes below — re-insert spaces before splitting.
    text = normalize_notice_text(text)
    matches = list(_TN_TOTAL_RE.finditer(text))
    if not matches:
        return []

    county = (county or "").lower().strip()
    blocks = [text[: matches[0].start()]]  # first parcel + preamble
    for i in range(1, len(matches)):
        blocks.append(text[matches[i - 1].end(): matches[i].start()])

    # Pre-import URL builders (avoid circular imports at module load)
    try:
        from .gis_urls import get_tn_gis_url
        from .nc_gis_lookup import (
            build_google_maps_url,
            build_google_maps_topo_url,
            build_satellite_url,
            build_street_view_url,
        )
        _has_urls = True
    except Exception:
        _has_urls = False

    parcels: List[PropertyData] = []
    for blk in blocks:
        if not blk.strip():
            continue
        address = _tn_extract_address(blk)
        parcel_no = _tn_extract_parcel(blk)
        acres = _tn_parse_acres(blk)
        key = parcel_no or address
        if not key:
            # No stable identifier (no parcel id and no street address) — skip
            # rather than emit an un-keyed, non-dedupable row.
            continue
        desc = blk.strip()
        prop: PropertyData = {
            "source": "tn_publicnotice",
            "source_listing_id": f"{county}:{key}",
            "url": detail_url,
            "address": address,
            "city": None,
            "county": county,
            "state": "TN",
            "zip_code": None,
            "latitude": None,
            "longitude": None,
            "price": None,
            "acres": acres,
            "description": desc,
            "property_type": kind,
            "auction_date": auction_date,
            "parcel_number": parcel_no,
            "raw_source_text": desc,
            "raw_paragraph": desc,
        }
        if _has_urls and address:
            try:
                prop["google_maps_url"] = build_google_maps_url(None, None, address, None, county, state="TN")
                prop["google_maps_topo_url"] = build_google_maps_topo_url(None, None, address, None, county, state="TN")
                prop["google_maps_satellite_url"] = build_satellite_url(None, None, address, None, county, state="TN")
                prop["google_maps_street_url"] = build_street_view_url(None, None, address, None, county, state="TN")
                prop["gis_url"] = get_tn_gis_url(county, parcel_no or "")
            except Exception:
                pass
        parcels.append(prop)
    return parcels


class TNPublicNoticeScraper(PublicNoticeScraper):
    """Scraper for TN public foreclosure notices from tnpublicnotice.com."""

    SOURCE_NAME = "tn_publicnotice"
    BASE_URL = TNFORECLOSURES_BASE_URL
    TURNSTILE_SITE_KEY = TNFORECLOSURES_TURNSTILE_SITE_KEY

    def __init__(
        self,
        search_type: str = "foreclosure",
        delay: float = 1.5,
        # Proxy by default (reverted 2026-10-18): tnpublicnotice.com began
        # serving direct egress the app-level block "You are not permitted
        # to view public notices from this computer ... contact IPA" (~since
        # 10/06), while the grid kept working — every detail silently
        # failed with "detail content unavailable". Through the configured
        # proxy the detail page instead shows the Turnstile gate, and the
        # retried-click in-browser solver passes it live (verified
        # 2026-10-18, full trustee notice rendered + PDF link present).
        # Proxy OFF by decision 2026-12-14 (user): the proxy egress IP is the
        # one IPA block-flagged (2026-10-20), and direct egress is re-probed
        # honestly — a block page now raises + backs off instead of rotting
        # silently. config.PROXY_URL is also unset by default now; the env
        # var can re-enable it per-deployment if a fresh IP ever lands.
        use_proxy: bool = False,
        solve_captcha: bool = True,
        lookback_days: int = LOOKBACK_DAYS,
    ):
        super().__init__(search_type=search_type, delay=delay,
                         use_proxy=use_proxy, solve_captcha=solve_captcha,
                         lookback_days=lookback_days)

    def _get_target_counties(self) -> set[str]:
        return COUNTY_SET

    def _county_from_grid_text(self, full_text: str) -> Optional[str]:
        """Pull the TN publication county from a grid-row's text.

        Grid rows lead with an explicit marker
        ("<Paper> <Date> City: <city> County: <name> ...") — prefer it
        over property-county mentions deeper in the text (e.g. a
        Davidson-published notice for Montgomery County property must
        parse as Davidson, not Montgomery). The marker sits inside the
        first ~150 chars, so only search the row head.
        """
        if not full_text:
            return None
        m = re.search(
            r"County:\s*([A-Z][A-Za-z]+(?:\s+[A-Z][a-z]+"
            r"(?=\s+[A-Z]{2,}|\s*[^A-Za-z\s]|$))?)",
            full_text[:200])
        if m:
            return m.group(1).strip()
        for pat in (
            r"TENNESSEE\s*[,:]?\s*([A-Z][A-Za-z]+(?:\s+[A-Z][A-Za-z]+)?)\s+COUNTY",
            r"([A-Z][A-Za-z]+(?:\s+[A-Z][A-Za-z]+)?)\s+COUNTY\s*[,:]?\s*TENNESSEE",
            r"(?:at\s+the\s+\w+\s+(?:door|entrance|breezeway|steps|lobby)[^,]*,"
            r"\s*)([A-Z][A-Za-z]+(?:\s+[A-Z][A-Za-z]+)?)\s+County\s*Courthouse",
            r"([A-Z][A-Za-z]+(?:\s+[A-Z][A-Za-z]+)?)\s+County\s*Courthouse",
        ):
            m = re.search(pat, full_text, re.IGNORECASE)
            if m:
                return m.group(1).strip()
        return None

    @staticmethod
    def _is_publication_notice(text: str) -> bool:
        """Skip court *service* publications that are not parcel sales.

        tnpublicnotice.com mixes in service-by-publication filings used to
        serve defendants: "NOTICE OF PUBLICATION" for non-resident /
        cannot-be-located parties (e.g. consolidated delinquent-taxpayer
        lists), and "ORDER OF PUBLICATION" in delinquent-tax suits ordering
        service on Exhibit-A defendant lists (answer-or-default language,
        clerk certificates of mailing). These name no single parcel and hold
        no auction, so they must not become "properties".

        Matching is spaceless: PDF-extracted text often arrives with all
        inter-word spaces stripped ("ORDEROFPUBLICATION"), which the
        space-dependent check below would otherwise miss.  Hyphens and
        commas are stripped too, so hyphenated roster headers like
        "Deceased, Non-Resident, Not-To-Be-Found" still match.

        Caption-less Exhibit-A roster chunks (PDF splits drop the court
        header) are caught via the roster markers EXHIBITA /
        UNKNOWNHEIRSOF + the "Not-To-Be-Found" / "Deceased, Non-Resident"
        roster header — genuine trustee/tax sales that merely mention
        "unknown heirs" lack those header phrases and are kept.
        """
        if not text:
            return False
        # Strip ALL non-word punctuation, not just spaces/commas/hyphens:
        # HTML notices print the roster header with quotes and no glue is
        # possible ("Exhibit \"A\"" -> EXHIBIT"A" would never match
        # EXHIBITA; #470 slipped past this filter that way).
        t = re.sub(r"\W+", "", normalize_notice_text(text).upper())
        if not any(
            k in t
            for k in (
                "NOTICEOFPUBLICATION",
                "NOTICEBYPUBLICATION",
                "ORDEROFPUBLICATION",
                "ORDERFORPUBLICATION",
                "SERVICEBYPUBLICATION",
                "EXHIBITA",
                "UNKNOWNHEIRSOF",
            )
        ):
            return False
        return any(
            k in t
            for k in (
                "NONRESIDENT", "CANNOTBELOCATED", "RETURNOFPROCESS",
                "SERVICEOFPROCESS", "ORDERFORSERVICE",
                "FILEANANSWER", "JUDGMENTBYDEFAULT",
                "DEFAULTJUDGMENT", "ANSWEROROTHERDEFENSE",
                "NOTTOBEFOUND", "DECEASEDNONRESIDENT",
            )
        )

    def scrape(self) -> List[PropertyData]:  # -> List[PropertyData]
        """Run the scraper: search tnpublicnotice.com and extract qualifying cases."""
        print(f"\n  TN PUBLIC NOTICE FORECLOSURES - {len(COUNTY_SET)} target counties")
        print(f"  Search type: {self.search_type}")
        print(f"  Proxy: {'enabled' if self.use_proxy else 'disabled'}")
        print(f"  Captcha solving: {'enabled' if self.solve_captcha else 'disabled (search only)'}")
        print()

        properties = []

        proxy_cfg = {"server": config.PROXY_URL} if self.use_proxy and config.PROXY_URL else None

        from .base import camoufox_context
        with camoufox_context(proxy=proxy_cfg) as page:
            page.set_viewport_size({"width": 1920, "height": 1080})
            page.set_extra_http_headers({
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            })

            try:
                print("  [1/4] Connecting to tnpublicnotice.com ...", end=" ", flush=True)
                # domcontentloaded: the site's long-poll traffic often keeps
                # networkidle from settling (Dec-12-2026 run died on it).
                page.goto(self.BASE_URL + "/", wait_until="domcontentloaded",
                          timeout=60000)
                session_id = self._extract_session(page.url)
                if not session_id:
                    logger.error("Could not extract session ID")
                    return []
                print(f"session={session_id}")

                print("  [2/4] Searching foreclosure notices ...", end=" ", flush=True)
                self._search_foreclosures(page)
                print("done")

                print("  [3/4] Parsing results, one county search at a time ...")
                cutoff = datetime.date.today() - datetime.timedelta(days=self._window_days())
                print(f"  Recency cutoff: {cutoff.isoformat()} (last {self._window_days()} days)")

                all_records = []
                seen_pk = set()

                def _collect(recs, county: str) -> bool:
                    """Collect one page; flag the county tainted on leaks.

                    A row counts as foreign only when NEITHER its
                    publication county NOR any property/venue county
                    mention matches the searched county (a Knox-published
                    notice for a Sevier County Courthouse sale legitimately
                    belongs to a Sevier search).
                    """
                    nonlocal tainted
                    stop = False
                    for r in recs:
                        pk = r.get("pk_id")
                        if pk in seen_pk:
                            continue
                        seen_pk.add(pk)
                        text = r.get("full_text") or ""
                        rc = (r.get("county") or "").lower().strip().replace(" ", "_") or None
                        if (rc and rc != county
                                and not _row_mentions_county(text, county)):
                            tainted = True
                        d = _parse_notice_date(r.get("full_text") or "")
                        if d is not None and d < cutoff:
                            stop = True
                            break
                        county_recs.append(r)
                    return stop

                def _walk_county_pages(county: str) -> None:
                    """Page through the current county grid until the
                    lookback stop or 50 pages."""
                    stop = _collect(self._parse_grid_records(page), county)
                    print(f"    [{county}] page 1: {len(county_recs)} kept "
                          f"(total {len(all_records) + len(county_recs)})")
                    info = self._page_info(page)
                    page_no = 1
                    if not info:
                        return
                    cur, total = info["cur"], info["total"]
                    while cur < total and not stop and page_no < 50:
                        if not self._goto_next_page(page, cur + 1):
                            break
                        page_no += 1
                        before = len(county_recs)
                        stop = _collect(self._parse_grid_records(page),
                                        county)
                        print(f"    [{county}] page {page_no}: "
                              f"+{len(county_recs) - before} kept "
                              f"(total {len(all_records) + len(county_recs)})")
                        nxt = self._page_info(page)
                        if not nxt:
                            break
                        cur, total = nxt["cur"], nxt["total"]

                for county in sorted(COUNTY_SET):
                    if not self._set_county_filter(page, county):
                        logger.error("skipping %s: county filter unavailable",
                                     county)
                        continue
                    self._submit_county_search(page)
                    self._widen_grid(page)
                    county_recs: list = []
                    tainted = False
                    _walk_county_pages(county)
                    if tainted:
                        # Filter leaked: unparseable rows can't be trusted
                        # to this county, so leave them for the target
                        # filter to drop (previous behavior).
                        logger.warning(
                            "%s search leaked foreign rows; %d unparseable "
                            "row(s) not attributed", county,
                            sum(1 for r in county_recs
                                if not (r.get("county") or "").strip()))
                    else:
                        # Clean server-side filter: unparseable rows came
                        # from this county's search — attribute them instead
                        # of dropping (previously lost entirely).
                        for r in county_recs:
                            if not (r.get("county") or "").strip():
                                r["county"] = county.replace("_", " ").title()
                    all_records.extend(county_recs)

                records = all_records
                print(f"  Found {len(records)} notices in last {self._window_days()} days")

                target_records = [r for r in records if (r.get("county") or "").lower().replace(" ", "_") in COUNTY_SET]
                print(f"  {len(target_records)} in target counties")

                # Pre-filter: court *service* publications are dropped so we
                # don't burn a Turnstile solve on them. Mortgage/deed-of-trust
                # (bank) foreclosures are KEPT for the Mtg tab — only the
                # authoritative detail-level check below decides tax vs mtg.
                pre_filtered = []
                mortgage_kept = 0
                publication_skipped = 0
                for r in target_records:
                    grid_text = r.get("full_text") or ""
                    if self._is_publication_notice(grid_text):
                        publication_skipped += 1
                        log_raw(
                            self.SOURCE_NAME,
                            listing_id=r.get("sp_case") or r.get("pk_id"),
                            county=r.get("county"), state="TN",
                            decision="dropped_publication",
                            reason="court service publication (no parcel/auction)",
                            raw_text=grid_text,
                        )
                    else:
                        if self._is_mortgage_foreclosure(grid_text):
                            mortgage_kept += 1
                        pre_filtered.append(r)
                target_records = pre_filtered
                print(f"  {mortgage_kept} mortgage/bank foreclosures kept for Mtg tab; "
                      f"{publication_skipped} dropped as court publications; "
                      f"{len(target_records)} candidate notices remain")

                print(f"  [4/4] Extracting details ({len(target_records)} cases) ...")
                for i, rec in enumerate(target_records):
                    print(f"    [{i+1}/{len(target_records)}] {rec['sp_case'] or rec['pk_id']} - {rec.get('county', '?')}",
                          end=" ", flush=True)
                    props = self._extract_detail(page, session_id, rec)
                    if props:
                        print(f"-> {len(props)} qualifying parcel(s)")
                        properties.extend(props)
                    else:
                        print("(skipped)")

            finally:
                pass

        properties = dedup_by_content(properties)
        return properties

    # ---- browser interactions ---------------------------------------------

    def _search_foreclosures(self, page) -> None:
        page.select_option(
            'select[name="ctl00$ContentPlaceHolder1$as1$ddlPopularSearches"]',
            TNFORECLOSURES_POPULAR_SEARCH_VALUE,
        )
        page.wait_for_timeout(8000)
        try:
            page.select_option(PER_PAGE_SELECT, "50")
            page.wait_for_timeout(4000)
        except Exception as e:
            logger.warning("Could not raise per-page count: %s", e)

    def _extract_detail(self, page, session_id: str, record: dict) -> List[PropertyData]:
        """Navigate to detail page, pass the Turnstile gate, extract notice text.

        County-trustee tax-sale notices are consolidated tables of delinquent
        parcels, so we return one listing per parcel (see ``_tn_parse_parcels``).
        """
        pk_id = record["pk_id"]
        raw_text = self._extract_notice_text(page, session_id, pk_id)
        if not raw_text:
            return []

        # Authoritative classification on the full notice text: genuine
        # county-trustee tax sales -> Tax tab; mortgage/deed-of-trust (bank)
        # sales -> Mtg tab; anything else is dropped.
        if self._is_tax_foreclosure(raw_text):
            kind = "tax_foreclosure"
        elif self._is_mortgage_foreclosure(raw_text):
            kind = "mortgage_foreclosure"
        else:
            log_raw(
                self.SOURCE_NAME,
                listing_id=record.get("sp_case") or pk_id,
                county=record.get("county"), state="TN",
                decision="dropped_non_foreclosure",
                reason="neither tax-sale nor mortgage-foreclosure signal",
                raw_text=raw_text,
                url=f"{self.BASE_URL}/(S({session_id}))/Details.aspx?SID={session_id}&ID={pk_id}",
            )
            logger.info("Dropping non-foreclosure %s", pk_id)
            return []

        # Reject court *service* publications (non-resident / cannot-be-located
        # delinquent-taxpayer lists) even though they mention "delinquent tax" —
        # they name dozens of parties with no single parcel or auction.
        if self._is_publication_notice(raw_text):
            log_raw(
                self.SOURCE_NAME,
                listing_id=record.get("sp_case") or pk_id,
                county=record.get("county"), state="TN",
                decision="dropped_publication",
                reason="court service publication (non-resident service list)",
                raw_text=raw_text,
                url=f"{self.BASE_URL}/(S({session_id}))/Details.aspx?SID={session_id}&ID={pk_id}",
            )
            logger.info("Dropping court publication %s (non-resident service list)", pk_id)
            return []

        auction_date = _tn_extract_sale_date(raw_text)
        county = (record.get("county") or "").lower().strip()
        detail_url = f"{self.BASE_URL}/(S({session_id}))/Details.aspx?SID={session_id}&ID={pk_id}"

        # Source visibility: the on-page HTML is truncated to 1,000 chars
        # ("Web display limited") — full text means the PDF was grabbed.
        text_src = ("html-fallback" if "Web display limited" in raw_text
                    else "pdf-source")
        parcels = _tn_parse_parcels(raw_text, county, auction_date, detail_url, kind=kind)
        if parcels:
            log_raw(
                self.SOURCE_NAME,
                listing_id=record.get("sp_case") or pk_id,
                county=record.get("county"), state="TN",
                decision="kept_tax" if kind == "tax_foreclosure" else "kept_mortgage",
                reason=f"{len(parcels)} parcel(s) split [{text_src}]",
                raw_text=raw_text, url=detail_url,
            )
            return parcels

        # Fallback: single consolidated record (no parseable parcel table).
        # Mortgage trustee sales are single-property notices, so they land here.
        # Consolidated multi-parcel LISTS (delinquent-tax suits with parcel
        # tables but no Total:$ split markers) get no row: no single address
        # is attributable, and any extracted one would mislead.
        if _TN_LIST_HEADER_RE.search(normalize_notice_text(raw_text)) or (
                len(_TN_PARCEL_ID_RE.findall(raw_text))
                + len(_TN_LABELED_PARCEL_RE.findall(raw_text))) >= 5:
            log_raw(
                self.SOURCE_NAME,
                listing_id=record.get("sp_case") or pk_id,
                county=record.get("county"), state="TN",
                decision="dropped_no_key",
                reason="multi-parcel list without per-parcel splits",
                raw_text=raw_text, url=detail_url,
            )
            return []
        # TN-specific extraction first (venue + courthouse aware), shared
        # generic extractor as backup.
        _tn_fb_address = _tn_extract_address(raw_text, county)
        acres = self._extract_acreage(raw_text)
        if acres is not None and acres < config.MIN_ACRES:
            log_raw(
                self.SOURCE_NAME,
                listing_id=record.get("sp_case") or pk_id,
                county=record.get("county"), state="TN",
                decision="dropped_acres",
                reason=f"acres {acres} below MIN_ACRES {config.MIN_ACRES}",
                raw_text=raw_text, url=detail_url,
            )
            return []
        address = _tn_fb_address or extract_street_address(raw_text)
        if address and _JUNK_ADDR_RE.search(address):
            # Shared fallback has no deed-prose filter ("2023 and of record").
            address = None
        if address and not _tn_fb_address:
            # Generic fallback also lacks the attorney-office filter: drop
            # it when every occurrence sits next to contact markers.
            cand, pos, clean = address, raw_text.find(address), False
            while pos != -1:
                if not _CONTACT_AFTER_RE.search(raw_text[pos:pos + len(cand) + 150]) \
                        and not _reject_match(raw_text, pos, cand):
                    clean = True
                    break
                pos = raw_text.find(cand, pos + 1)
            if not clean:
                address = None
        parcel_no = _tn_extract_parcel(raw_text)
        prop: PropertyData = {
            "source": self.SOURCE_NAME,
            "source_listing_id": record.get("sp_case") or pk_id,
            "url": detail_url,
            "address": address,
            "city": None,
            "county": county,
            "state": "TN",
            "zip_code": None,
            "latitude": None,
            "longitude": None,
            "price": None,
            "acres": acres,
            "description": raw_text[:2000],
            "property_type": kind,
            "image_url": None,
            "auction_date": auction_date,
            "parcel_number": parcel_no,
            "raw_source_text": raw_text,
            "raw_paragraph": raw_text,
        }
        log_raw(
            self.SOURCE_NAME,
            listing_id=record.get("sp_case") or pk_id,
            county=record.get("county"), state="TN",
            decision="kept_tax" if kind == "tax_foreclosure" else "kept_mortgage",
            reason=f"single consolidated record [{text_src}]",
            raw_text=raw_text, url=detail_url,
        )
        if address:
            try:
                from .gis_urls import get_tn_gis_url
                from .nc_gis_lookup import (
                    build_google_maps_url,
                    build_google_maps_topo_url,
                    build_satellite_url,
                    build_street_view_url,
                )
                prop["google_maps_url"] = build_google_maps_url(None, None, address, None, county, state="TN")
                prop["google_maps_topo_url"] = build_google_maps_topo_url(None, None, address, None, county, state="TN")
                prop["google_maps_satellite_url"] = build_satellite_url(None, None, address, None, county, state="TN")
                prop["google_maps_street_url"] = build_street_view_url(None, None, address, None, county, state="TN")
                prop["gis_url"] = get_tn_gis_url(county, parcel_no or "")
            except Exception:
                pass
        return [prop]


def scrape_with_enrichment(
    solve_captcha: bool = True,
    enrich: bool = True,
    lookback_days: int = LOOKBACK_DAYS,
) -> List[PropertyData]:
    """Run TN foreclosure scraper with optional TNMap enrichment."""
    from .tnmap import enrich_with_tnmap

    scraper = TNPublicNoticeScraper(solve_captcha=solve_captcha,
                                    lookback_days=lookback_days)
    properties = scraper.run()

    if enrich and properties:
        try:
            properties = enrich_with_tnmap(properties)
        except Exception as e:
            logger.warning("TNMap enrichment failed (keeping scraped props): %s", e)

    return properties
